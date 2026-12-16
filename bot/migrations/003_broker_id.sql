-- 003: keep the broker's own order id next to the bot's client id (T13).
ALTER TABLE orders ADD COLUMN broker_id TEXT;
CREATE INDEX IF NOT EXISTS idx_orders_broker ON orders (broker_id);
