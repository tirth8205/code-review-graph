select id, customer_id, amount, created_at
from {{ source('shop', 'orders') }}
