# minh duc nguyen 9002756
# load test for plateform, 500 users spread over 5 restaurants
#
# how to run it (from the test droplet or my laptop):
#   locust -f locustfile.py --headless -u 500 -r 1.7 -t 15m \
#          --host https://pdt-m2.duckdns.org --html report.html --csv results
#
# -u 500 is 500 users, -r 1.7 gives about a 5 min ramp up, -t 15m is ramp plus a 10 min hold
# report.html and the results csv files are the evidence for the report
#
# pass rule (r6): errors at most 0.1% and p95 at most 800 ms
# the script exits with a non zero code if either one fails
import random

import requests
from locust import HttpUser, between, events, task

TENANTS = ["pizzaplace", "sushibar", "tacotruck", "noodlehouse", "burgerjoint"]
MENUS = {}  # slug to list of menu item ids, filled in when the test starts

DISHES = ["Margherita", "Pad Thai", "Miso Soup", "Fish Tacos", "Cheeseburger",
          "Caesar Salad", "Ramen", "Spring Rolls", "Brownie", "Iced Tea", "Dumplings", "Curry"]


@events.test_start.add_listener
def seed(environment, **_):
    # register the restaurants and give each one 10+ menu items, safe to run twice
    host = environment.host.rstrip("/")
    for slug in TENANTS:
        r = requests.post(f"{host}/api/v1/tenants",
                          json={"slug": slug, "name": slug.title(), "owner_email": f"{slug}@example.com"},
                          timeout=30)
        if r.status_code not in (201, 409):
            raise RuntimeError(f"Could not register {slug}: {r.status_code} {r.text}")
        hdr = {"X-Tenant": slug}
        menu = requests.get(f"{host}/public/menu", headers=hdr, timeout=30).json()["items"]
        for i in range(max(0, 10 - len(menu))):
            requests.post(f"{host}/menu/items", headers=hdr, timeout=30, json={
                "name": DISHES[i % len(DISHES)], "price": round(random.uniform(5, 25), 2),
                "category": random.choice(["Starters", "Mains", "Drinks"]),
                "image_key": f"/tenants/{slug}/dishes/{i}.jpg"})
        menu = requests.get(f"{host}/public/menu", headers=hdr, timeout=30).json()["items"]
        MENUS[slug] = [m["id"] for m in menu]
    print(f"seeded tenants: { {k: len(v) for k, v in MENUS.items()} }")


class Diner(HttpUser):
    wait_time = between(1, 3)  # short pause between actions

    def on_start(self):
        self.slug = random.choice(TENANTS)
        self.headers = {"X-Tenant": self.slug}

    @task(5)
    def browse_menu(self):
        self.client.get("/public/menu", headers=self.headers, name="GET /public/menu")

    @task(2)
    def checkout(self):
        items = [{"item_id": random.choice(MENUS[self.slug]), "quantity": random.randint(1, 3)}
                 for _ in range(random.randint(1, 4))]
        self.client.post("/orders", headers=self.headers, name="POST /orders", json={
            "customer_name": f"Customer {random.randint(1, 9999)}",
            "contact": "test@example.com", "items": items})

    @task(1)
    def health(self):
        self.client.get("/healthz/db", name="GET /healthz/db")


@events.quitting.add_listener
def check_thresholds(environment, **_):
    s = environment.stats.total
    p95 = s.get_response_time_percentile(0.95)
    fail_pct = s.fail_ratio * 100
    print(f"\nr6 check -> p95: {p95:.0f} ms (<=800), errors: {fail_pct:.3f}% (<=0.1)")
    environment.process_exit_code = 0 if (p95 <= 800 and fail_pct <= 0.1) else 1
