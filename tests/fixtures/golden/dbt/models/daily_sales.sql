{{ config(materialized='table') }}

select date(created_at) as day, sum(amount) as total
from {{ ref('stg_orders') }}
group by 1
