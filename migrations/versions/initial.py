from alembic import op

revision = "001"
down_revision = None


def upgrade():
    op.execute("""
create table users(id text primary key default gen_random_uuid(), email text unique, password text, role text not null check(role in ('CUSTOMER','RIDER','RESTAURANT','ADMIN')),enabled boolean default true not null);
create table refresh_tokens(id text primary key, user_id text references users, expires_at timestamptz not null);
create table customers(id text primary key references users);
create table restaurants(id text primary key references users, name text, lat float8 not null,lng float8 not null);
create table riders(id text primary key references users,capacity int not null check(capacity>0), active_orders int not null default 0 check(active_orders between 0 and capacity),available boolean not null default true,created_at timestamptz default now());
create table orders(id text primary key default gen_random_uuid(),customer_id text not null references customers,restaurant_id text not null references restaurants,status text not null default 'PLACED' check(status in ('PLACED','ACCEPTED','READY','PICKED_UP','DELIVERED','CANCELLED')),payment_status text not null default 'UNPAID',total bigint not null check(total>0),pickup_lat float8 not null,pickup_lng float8 not null,delivery_lat float8 not null,delivery_lng float8 not null,assigned_rider_id text references riders,created_at timestamptz default now(),accepted_at timestamptz,ready_at timestamptz,picked_up_at timestamptz,delivered_at timestamptz,cancelled_at timestamptz,updated_at timestamptz default now(),version int default 1,next_dispatch timestamptz default now(),cycle int default 0);
create index waiting on orders(next_dispatch) where status='READY' and assigned_rider_id is null;
create index mine on orders(customer_id,created_at);
create index incoming on orders(restaurant_id,created_at);
create index trips on orders(assigned_rider_id,status);
create table order_items(order_id text references orders,name text, quantity int,price bigint);
create index items on order_items(order_id);
create table order_status_history(order_id text references orders,status text,created_at timestamptz default clock_timestamp());
create index timeline on order_status_history(order_id,created_at);
create table idempotency_keys(customer_id text references customers,endpoint text,key text,fingerprint text,order_id text references orders,response_status int,response jsonb,created_at timestamptz default now(),primary key(customer_id,endpoint,key));
create table payments(order_id text primary key references orders,amount bigint,created_at timestamptz default now());
create table payment_webhook_events(id text primary key, fingerprint text,order_id text references orders,created_at timestamptz default now());
create table dispatch_offers(id text primary key default gen_random_uuid(),order_id text not null references orders,rider_id text not null references riders,status text not null default 'PENDING' check(status in ('PENDING','ACCEPTED','REJECTED','EXPIRED','CANCELLED')),distance_km float8,attempt int,cycle int,created_at timestamptz not null,expires_at timestamptz not null,accepted_at timestamptz);
create unique index pending on dispatch_offers(order_id) where status='PENDING';
create index deadline on dispatch_offers(expires_at) where status='PENDING';
create index inbox on dispatch_offers(rider_id,status);
create index attempts on dispatch_offers(order_id,attempt);
create table dispatch_attempts(order_id text references orders,offer_id text references dispatch_offers,result text,created_at timestamptz default clock_timestamp());
create index outcomes on dispatch_attempts(order_id);
create table rider_assignments(order_id text primary key references orders,rider_id text not null references riders,offer_id text unique references dispatch_offers,created_at timestamptz default clock_timestamp(),released_at timestamptz);
create index carrying on rider_assignments(rider_id) where released_at is null;
create table outbox_events(id bigserial primary key,order_id text references orders,kind text,due timestamptz default clock_timestamp(),published timestamptz);
create index due on outbox_events(due) where published is null;
create table delivery_delay_events(order_id text references orders,reason text,created_at timestamptz default now(),primary key(order_id,reason));
create table support_queries(order_id text references orders,mode text,created_at timestamptz default now());
create table audit_logs(order_id text references orders,actor text,action text,created_at timestamptz default clock_timestamp());
""")
