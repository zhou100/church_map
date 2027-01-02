-- Grain: one 3-digit US ZIP prefix; states are the allowed USPS codes at that prefix.
select lpad(btrim(zip_prefix::text), 3, '0') as prefix,
       nullif(btrim(states), '') as states
from {{ ref('zip_state_prefixes') }}
