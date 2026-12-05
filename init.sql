-- minh duc nguyen 9002756
-- plateform_user only owns the plateform database by default
-- it needs rights on the tenant_ schemas so it can run create database
-- run this once as mysql root
GRANT ALL PRIVILEGES ON `tenant\_%`.* TO 'plateform_user'@'%';
FLUSH PRIVILEGES;
