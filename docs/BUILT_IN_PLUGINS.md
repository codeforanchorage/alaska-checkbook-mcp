# Built-in Plugins Reference

This fork ships one plugin.

## `alaska_checkbook`

Read-only tools over Checkbook Alaska, the State of Alaska's unaudited
payments and monthly revenue, answered from a snapshot. The tools, the fields
and the data's traps are documented in [CHECKBOOK.md](CHECKBOOK.md).

### Configuration

```yaml
plugins:
  alaska_checkbook:
    enabled: true
    snapshot_path: "data/alaska_checkbook.sqlite"
    timeout: 10
    live_check_timeout: 10
    aggregate_vendors:
      - "Miscellaneous Benefits"
```

[`config-alaska-checkbook.yaml`](../config-alaska-checkbook.yaml) is the
complete configuration this fork deploys.

### Tools

Tool names carry the plugin prefix on the wire, for example
`alaska_checkbook__spending_stats`.

- `data_status()`
- `spending_stats(group_by, stat_type, order, limit, …filters)`
- `search_by_vendor(name, limit, …filters)`
- `top_vendors(limit, exclude_aggregates, …filters)`
- `get_line_items(…filters, fields, order_by, limit, offset)`
- `list_field_values(field, contains, fiscal_year, department, order, limit)`
- `query_checkbook(where, fields, order_by, limit, offset)`
- `revenue_stats(group_by, order, limit, exclude_fund_only, …filters)`

## Upstream plugins not in this fork

Upstream OpenContext also has generic `ckan`, `arcgis` and `socrata` plugins.
This fork does not use them and they were deleted here; they remain in
[CityOfBoston/OpenContext](https://github.com/CityOfBoston/OpenContext).

## Custom plugins

To serve a different data source, write a plugin in `custom_plugins/` and
enable it in place of this one. See the
[Custom Plugins Guide](CUSTOM_PLUGINS.md).
