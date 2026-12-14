select
    event_id,
    line_id,
    started_at,
    ended_at,
    reason_code,
    downtime_minutes
from {{ ref('raw_downtime_events') }}
