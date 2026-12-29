export type ColumnType =
  | 'text'
  | 'integer'
  | 'number'
  | 'boolean'
  | 'date'
  | 'datetime'
  | 'enum'
  | 'cidr';

export type AlignType = 'left' | 'right' | 'center';
export type SortDirection = 'asc' | 'desc';
export type SyncStatus = 'idle' | 'running' | 'ok' | 'error';

export interface AuthStatusResponse {
  authenticated: boolean;
  needs_setup: boolean;
  username: string | null;
  setup_token_required?: boolean;
}

export interface ColumnSpec {
  key: string;
  label: string;
  type: ColumnType;
  width: number | null;
  min_width: number;
  align: AlignType;
  searchable: boolean;
  filterable: boolean;
  facetable: boolean;
  sortable: boolean;
  format: string | null;
  link_template?: string | null;
  cell_action?: string | null;
}

export interface ActionSpec {
  id: string;
  label: string;
  kind: 'button' | 'upload';
  description: string | null;
  confirm: string | null;
}

export interface ToolbarControlSpec {
  id: string;
  kind: string;
  label: string;
  placeholder: string | null;
  tone?: 'default' | 'danger' | 'warning' | null;
  is_scope?: boolean;
}

export interface ToolbarOption {
  value: string;
  label: string;
  count?: number;
  default?: boolean;
}

export interface RowHighlightSpec {
  column: string;
  equals: string;
  tone: 'critical' | 'danger' | 'warning' | 'info' | 'success' | 'muted' | 'neutral' | 'dark';
  case_insensitive?: boolean;
}

export interface RowGapSpec {
  kind: string;
  from_column: string;
  to_column: string;
  prefix_column: string | null;
  label: string | null;
}

export interface BlockSummary {
  id: string;
  title: string;
  group_id: string;
  group: string | null;
  group_order?: number;
  icon: string;
  order: number;
  description: string | null;
  sync_status: SyncStatus;
  data_version: number;
  last_synced_at: string | null;
  last_error: string | null;
  row_count_estimate: number;
}

export interface BlockGroupSummary {
  id: string;
  title: string;
  order: number;
  description: string | null;
}

export interface BlocksCatalogResponse {
  blocks: BlockSummary[];
  groups: BlockGroupSummary[];
}

export type SettingFieldType =
  | 'text'
  | 'password'
  | 'url'
  | 'number'
  | 'boolean'
  | 'textarea'
  | 'select'
  | 'time'
  | 'items_list';

export interface SettingOption {
  value: string;
  label: string;
}

export interface SettingListColumnSpec {
  key: string;
  label: string;
  type: 'text' | 'select';
  placeholder: string | null;
  required: boolean;
  unique: boolean;
  default: string | null;
  options?: SettingOption[];
  width?: string | null;
}

export type SettingListRow = Record<string, string>;

export interface SettingVisibleWhen {
  key: string;
  value: string;
}

export interface SettingFieldItem {
  key: string;
  label: string;
  type: SettingFieldType;
  secret: boolean;
  placeholder: string | null;
  description: string | null;
  required: boolean;
  default: string | number | boolean | null;
  section: string | null;
  section_url: string | null;
  section_description: string | null;
  options?: SettingOption[];
  min_value?: number | null;
  max_value?: number | null;
  step?: number | null;
  visible_when?: SettingVisibleWhen | null;
  layout?: string | null;
  list_columns?: SettingListColumnSpec[];
  add_button_label?: string | null;
  empty_list_text?: string | null;
  value: string | boolean | SettingListRow[];
  has_value: boolean;
  updated_at: string | null;
}

export interface CollectorScheduleSummary {
  block_id: string;
  block_title: string;
  section: string;
  enabled: boolean;
  mode: 'interval_minutes' | 'interval' | 'daily';
  interval_hours: number;
  interval_minutes?: number;
  interval_seconds?: number;
  daily_time: string;
  timezone: string;
  run_on_start: boolean;
  last_synced_at: string | null;
  next_run_at: string | null;
}

export interface ConnectionTestSpec {
  id: string;
  section: string;
  label: string;
  description: string | null;
}

export interface ConnectionTestResponse {
  test_id: string;
  section: string;
  ok: boolean;
  message: string;
  duration_ms: number;
  details: Record<string, unknown>;
}

export interface GroupSettingsResponse {
  group_id: string;
  group_title: string;
  description: string | null;
  fields: SettingFieldItem[];
  schedules?: CollectorScheduleSummary[];
  connection_tests?: ConnectionTestSpec[];
}

export interface SortSpec {
  column: string;
  direction: SortDirection;
}

export interface BlockViewSpec {
  id: string;
  label: string;
  default: boolean;
  description: string | null;
}

export interface ImportXlsxMode {
  id: string;
  label: string;
}

export interface ImportXlsxResponse {
  status: string;
  mode: string;
  row_count?: number;
  imported?: number;
  updated?: number;
  skipped?: number;
  summary?: string;
}

export interface BlockMeta extends BlockSummary {
  pk_column: string;
  page_size: number;
  default_sort: SortSpec;
  columns: ColumnSpec[];
  actions: ActionSpec[];
  toolbar_controls: ToolbarControlSpec[];
  toolbar_options?: Record<string, ToolbarOption[]>;
  row_gap?: RowGapSpec | null;
  row_highlights?: RowHighlightSpec[];
  global_search_enabled?: boolean;
  global_search_placeholder?: string | null;
  export_xlsx_enabled?: boolean;
  import_xlsx_enabled?: boolean;
  import_xlsx_modes?: ImportXlsxMode[];
  import_xlsx_hint?: string | null;
  active_view?: string | null;
  views?: BlockViewSpec[];
  dynamic_columns?: boolean;
}

export interface ColumnFilter {
  contains?: string;
  values?: string[];
  include_null?: boolean;
  min_value?: string;
  max_value?: string;
}

export type FilterMap = Record<string, ColumnFilter>;
export type CustomFilterMap = Record<string, string>;

export type RowRecord = Record<string, unknown>;

export interface TableRowsResponse {
  block_id: string;
  pk_column: string;
  rows: RowRecord[];
  offset: number;
  limit: number;
  has_more: boolean;
  filtered_total: number | null;
  table_total: number | null;
  toolbar_badges?: Record<string, number> | null;
  toolbar_options?: Record<string, ToolbarOption[]> | null;
  data_version: number;
  sync_status: SyncStatus;
  last_synced_at: string | null;
  last_error: string | null;
}

export interface FacetItem {
  value: string | null;
  is_null: boolean;
  count: number;
}

export interface FacetBounds {
  min: string | number | null;
  max: string | number | null;
}

export interface FacetsResponse {
  block_id: string;
  column: string;
  column_type: ColumnType;
  facetable: boolean;
  items: FacetItem[];
  offset: number;
  limit: number;
  has_more: boolean;
  distinct_total: number;
  bounds: FacetBounds | null;
}

export interface BlockUpdateEvent {
  block_id?: string;
  version?: number;
  sync_status?: SyncStatus;
  status_only?: boolean;
  last_error?: string | null;
  resync?: boolean;
  ts?: string;
}

export interface RtuStatusToggleResponse {
  status: string;
  action_id: number;
  equipment_id: number;
  equipment_name: string;
  full_number: string;
  enabled: boolean;
  status_before: string | null;
  status_after: string;
  verified: boolean;
  details: string;
}

export interface SmgSyslogNodeSummary {
  node_key: string;
  source_marker: string | null;
  node_name: string;
  address: string;
  timezone: string;
  is_configured: boolean;
  block_count: number;
  total_lines: number;
  total_raw_bytes: number;
  total_disk_bytes: number;
  has_active: boolean;
  last_received_at: string | null;
}

export interface SmgSyslogBucketSummary {
  value: number;
  block_count: number;
  line_count: number;
  disk_bytes: number;
  has_active: boolean;
}

export interface SmgSyslogArchiveBlockItem {
  id: number;
  node_key: string;
  source_marker: string | null;
  node_name: string;
  source_timezone: string;
  remote_ip: string;
  slot_local_start: string;
  interval_label: string;
  slot_minute: number;
  rel_path: string;
  is_active: boolean;
  is_compressed: boolean;
  line_count: number;
  raw_bytes: number;
  compressed_bytes: number | null;
  sha256: string | null;
  first_received_at: string | null;
  last_received_at: string | null;
  closed_at: string | null;
}

export interface SmgSyslogArchiveTreeResponse {
  nodes: SmgSyslogNodeSummary[];
  selected: {
    node_key: string | null;
    year: number | null;
    month: number | null;
    day: number | null;
    hour: number | null;
  };
  years: SmgSyslogBucketSummary[];
  months: SmgSyslogBucketSummary[];
  days: SmgSyslogBucketSummary[];
  hours: SmgSyslogBucketSummary[];
  blocks: SmgSyslogArchiveBlockItem[];
}

export interface SmgAntifraudAttr {
  key: string;
  value: string;
  avpair_key?: string;
  avpair_value?: string;
}

export interface SmgAntifraudTransaction {
  id: number;
  event_time: string | null;
  received_at: string | null;
  slot_local_start: string | null;
  call_ctx: string | null;
  request_id: string | null;
  packet_kind: string;
  port_name: string | null;
  radius_server: string | null;
  radius_group: number | null;
  radius_server_idx: number | null;
  request_type: string | null;
  acct_session_id: string | null;
  h323_conf_id: string | null;
  calling_station_id: string | null;
  called_station_id: string | null;
  in_trunk: string | null;
  out_trunk: string | null;
  reply_status: string;
  reply_time_ms: number | null;
  reply_message: string | null;
  release_cause: string | null;
  radius_server_name?: string | null;
  radius_server_role?: string | null;
  send_count?: number;
  attempts?: SmgAntifraudAttempt[];
  retries_exhausted?: boolean;
  call_released?: boolean;
  request_attrs: SmgAntifraudAttr[];
  request_attrs_inherited?: boolean;
  request_attrs_source_request_id?: string | null;
  reply_attrs: SmgAntifraudAttr[];
  raw_lines: string;
}

export interface SmgAntifraudAttempt {
  attempt: number;
  request_id?: string | null;
  server: string | null;
  ip: string;
  outcome: string;
  reply_time_ms: number | null;
  exhausted: boolean;
  closed: boolean;
  released: boolean;
}

export interface SmgAntifraudServerLine {
  server_name: string | null;
  server_ip: string | null;
  server_role: string | null;
  server_label: string;
  request_id: string;
  attempt: number;
  show_attempt: boolean;
  outcome: 'accept' | 'reject' | 'exhausted' | 'no_reply' | 'pending' | 'error' | string;
  outcome_label: string;
  reply_time_ms: number | null;
  released: boolean;
  formatted_line: string;
}

export interface SmgAntifraudSummary {
  category: string;
  exchange_status: string | null;
  delays: {
    dev: string | null;
    prod: string | null;
    parking: string | null;
  };
  servers: SmgAntifraudServerLine[];
}

export interface SmgAntifraudArchiveRef {
  id: number;
  node_key: string;
  node_name: string;
  source_timezone: string;
  slot_local_start: string;
  interval_label: string;
  is_active: boolean;
  is_compressed: boolean;
  line_count: number;
  raw_bytes: number;
  compressed_bytes: number | null;
}

export interface SmgAntifraudResponse {
  call: {
    detail_id: number;
    source_marker: string;
    node_name: string;
    source_timezone: string;
    call_time: string;
    call_date: string | null;
    call_hms: string | null;
    category: string | null;
    call_status: string | null;
    a_number: string | null;
    a_party: string | null;
    b_number: string | null;
    b_party: string | null;
    redirect_number: string | null;
    duration_sec: number;
    wait_sec: number | null;
    in_trunk: string | null;
    out_trunk: string | null;
    release_code: string | null;
    release_side: string | null;
    radius_acct_session_id: string | null;
    rejecting_radius_server: string | null;
    rejecting_radius_server_name?: string | null;
    global_callref: string | null;
    antifraud_status: string | null;
  };
  match_method: string;
  summary?: SmgAntifraudSummary;
  transactions: SmgAntifraudTransaction[];
  archive_blocks: SmgAntifraudArchiveRef[];
}

export interface SmgAntifraudArchiveContextResponse {
  scanned_files: number;
  needles: string[];
  line_count: number;
  lines: string[];
}

export interface SmgParkingPacketDetailResponse {
  id: number;
  loaded_at: string | null;
  packet_no: number;
  byte_offset: number;
  source_file: string;
  packet_time_utc: string | null;
  packet_time_local: string | null;
  smg_node_name: string | null;
  smg_source_marker: string | null;
  smg_timezone: string | null;
  packet_type: string | null;
  src_ip: string | null;
  dst_ip: string | null;
  src_port: number | null;
  dst_port: number | null;
  user_name: string | null;
  calling_station_id: string | null;
  called_station_id: string | null;
  src_number_in: string | null;
  dst_number_in: string | null;
  src_number_out: string | null;
  dst_number_out: string | null;
  in_trunk: string | null;
  out_trunk: string | null;
  remote_id: string | null;
  call_origin: string | null;
  call_type: string | null;
  request_type: string | null;
  nas_ip_address: string | null;
  nas_port: string | null;
  nas_port_type: string | null;
  framed_ip_address: string | null;
  acct_session_id: string | null;
  h323_conf_id: string | null;
  h323_gw_id: string | null;
  h323_gw_address: string | null;
  eltex_avpair: string | null;
  unix_timestamp: number | null;
  attributes: SmgAntifraudAttr[];
  raw_packet: string;
}
