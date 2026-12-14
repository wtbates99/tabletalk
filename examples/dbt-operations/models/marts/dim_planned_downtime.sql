select
    plan_id,
    line_id,
    starts_at,
    ends_at,
    activity
from {{ ref('raw_planned_downtime') }}
