select
    line_id,
    produced_at,
    units_good,
    units_scrap,
    loaded_at
from {{ ref('raw_line_output') }}
