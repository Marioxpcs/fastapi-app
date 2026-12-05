# minh duc nguyen 9002756
# database part: a platform schema plus one mysql schema for each restaurant
import os
import re
import threading
import time
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError, OperationalError

router = APIRouter()

# DATABASE_URL comes from docker-compose or a .env file, not from git
# looks like mysql+pymysql://plateform_user:<password>@db:3306/plateform
_engine = None


def get_engine():
    global _engine
    if _engine is None:
        _engine = create_engine(
            os.environ["DATABASE_URL"],
            pool_size=20,
            max_overflow=30,
            pool_pre_ping=True,
            pool_recycle=1800,
        )
    return _engine


SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,28}[a-z0-9]$")
_known_tenants = {}                 # slug to schema name, saves a lookup
_request_counts = defaultdict(int)  # requests per restaurant since the app started
_lock = threading.Lock()


def schema_for(slug: str) -> str:
    # slug already passed the regex so its safe to use as a name here
    return "tenant_" + slug.replace("-", "_")


def init_platform_db(retries: int = 15):
    for attempt in range(retries):
        try:
            with get_engine().begin() as conn:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS tenants (
                        slug VARCHAR(30) PRIMARY KEY,
                        name VARCHAR(100) NOT NULL,
                        plan VARCHAR(20) NOT NULL DEFAULT 'basic',
                        schema_name VARCHAR(40) NOT NULL,
                        owner_email VARCHAR(120) NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )"""))
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS usage_daily (
                        slug VARCHAR(30) NOT NULL,
                        day DATE NOT NULL,
                        orders INT NOT NULL DEFAULT 0,
                        PRIMARY KEY (slug, day)
                    )"""))
            print("platform schema ready")
            return
        except Exception as exc:  # db is not up yet
            print(f"db not ready ({exc.__class__.__name__}), retry {attempt + 1}/{retries}")
            time.sleep(2)


# work out the restaurant from the x-tenant header, or the first part of the host
def get_tenant(request: Request, x_tenant: Optional[str] = Header(default=None)) -> str:
    slug = (x_tenant or request.headers.get("host", "").split(".")[0]).lower()
    if not SLUG_RE.match(slug):
        raise HTTPException(400, "Missing or invalid tenant")
    if slug not in _known_tenants:
        with get_engine().connect() as conn:
            row = conn.execute(text("SELECT schema_name FROM tenants WHERE slug=:s"), {"s": slug}).first()
        if not row:
            raise HTTPException(404, "Unknown tenant")
        _known_tenants[slug] = row[0]
    with _lock:
        _request_counts[slug] += 1
    return slug


# request bodies
class TenantIn(BaseModel):
    slug: str
    name: str = Field(min_length=1, max_length=100)
    owner_email: str = Field(max_length=120)


class MenuItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    price: float = Field(gt=0)
    category: str = "Mains"
    image_key: Optional[str] = None


class OrderLine(BaseModel):
    item_id: int
    quantity: int = Field(ge=1, le=50)


class OrderIn(BaseModel):
    customer_name: str = Field(min_length=1, max_length=100)
    contact: str = Field(max_length=120)
    items: List[OrderLine] = Field(min_length=1)


# endpoints
@router.post("/api/v1/tenants", status_code=201)
def register_tenant(body: TenantIn):
    slug = body.slug.lower()
    if not SLUG_RE.match(slug):
        raise HTTPException(400, "Slug must be 3-30 chars: a-z, 0-9, hyphen")
    schema = schema_for(slug)
    try:
        with get_engine().begin() as conn:
            conn.execute(
                text("INSERT INTO tenants (slug, name, schema_name, owner_email) VALUES (:s,:n,:sc,:e)"),
                {"s": slug, "n": body.name, "sc": schema, "e": body.owner_email},
            )
    except IntegrityError:
        raise HTTPException(409, "Tenant already exists")
    with get_engine().connect() as conn:
        conn.execute(text(f"CREATE DATABASE IF NOT EXISTS `{schema}`"))
        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS `{schema}`.menu_items (
                id INT AUTO_INCREMENT PRIMARY KEY,
                category VARCHAR(50) NOT NULL,
                name VARCHAR(100) NOT NULL,
                price DECIMAL(8,2) NOT NULL,
                image_key VARCHAR(200)
            )"""))
        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS `{schema}`.orders (
                id INT AUTO_INCREMENT PRIMARY KEY,
                customer_name VARCHAR(100) NOT NULL,
                contact VARCHAR(120) NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'received',
                total DECIMAL(10,2) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )"""))
        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS `{schema}`.order_items (
                id INT AUTO_INCREMENT PRIMARY KEY,
                order_id INT NOT NULL,
                item_id INT NOT NULL,
                quantity INT NOT NULL,
                unit_price DECIMAL(8,2) NOT NULL,
                FOREIGN KEY (order_id) REFERENCES `{schema}`.orders(id)
            )"""))
        conn.commit()
    return {"slug": slug, "schema": schema, "url": f"https://{slug}.<your-domain>"}


@router.post("/menu/items", status_code=201)
def add_menu_item(body: MenuItemIn, slug: str = Depends(get_tenant)):
    schema = _known_tenants[slug]
    with get_engine().begin() as conn:
        res = conn.execute(
            text(f"INSERT INTO `{schema}`.menu_items (category, name, price, image_key) VALUES (:c,:n,:p,:i)"),
            {"c": body.category, "n": body.name, "p": body.price, "i": body.image_key},
        )
    return {"id": res.lastrowid}


@router.get("/public/menu")
def public_menu(slug: str = Depends(get_tenant)):
    schema = _known_tenants[slug]
    with get_engine().connect() as conn:
        rows = conn.execute(
            text(f"SELECT id, category, name, price, image_key FROM `{schema}`.menu_items ORDER BY id")
        ).mappings().all()
    return {"tenant": slug, "items": [{**r, "price": float(r["price"])} for r in rows]}


@router.post("/orders", status_code=201)
def place_order(body: OrderIn, slug: str = Depends(get_tenant)):
    schema = _known_tenants[slug]
    with get_engine().begin() as conn:
        total = Decimal("0")
        priced = []
        for line in body.items:
            row = conn.execute(
                text(f"SELECT price FROM `{schema}`.menu_items WHERE id=:i"), {"i": line.item_id}
            ).first()
            if not row:
                raise HTTPException(400, f"Item {line.item_id} not on this menu")
            priced.append((line, row[0]))
            total += row[0] * line.quantity
        res = conn.execute(
            text(f"INSERT INTO `{schema}`.orders (customer_name, contact, total) VALUES (:n,:c,:t)"),
            {"n": body.customer_name, "c": body.contact, "t": total},
        )
        order_id = res.lastrowid
        for line, price in priced:
            conn.execute(
                text(f"INSERT INTO `{schema}`.order_items (order_id, item_id, quantity, unit_price) VALUES (:o,:i,:q,:p)"),
                {"o": order_id, "i": line.item_id, "q": line.quantity, "p": price},
            )
        conn.execute(
            text("INSERT INTO usage_daily (slug, day, orders) VALUES (:s,:d,1) "
                 "ON DUPLICATE KEY UPDATE orders = orders + 1"),
            {"s": slug, "d": date.today()},
        )
    return {"order_id": order_id, "total": float(total), "status": "received"}


@router.get("/admin/usage")
def usage():
    out = []
    with get_engine().connect() as conn:
        tenants = conn.execute(text("SELECT slug, name, schema_name FROM tenants")).all()
        for slug, name, schema in tenants:
            n_orders, revenue = conn.execute(
                text(f"SELECT COUNT(*), COALESCE(SUM(total),0) FROM `{schema}`.orders")
            ).one()
            n_items = conn.execute(text(f"SELECT COUNT(*) FROM `{schema}`.menu_items")).scalar()
            out.append({
                "slug": slug, "name": name,
                "requests_since_start": _request_counts.get(slug, 0),
                "orders": n_orders, "revenue": float(revenue), "menu_items": n_items,
            })
    return {"tenants": out}


@router.get("/healthz/db")
def healthz_db():
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok", "db": "up"}
    except OperationalError:
        raise HTTPException(503, "db down")
