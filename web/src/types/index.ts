// Connection types
export interface Connection {
  id: string
  name: string
  url: string
  username: string
  password: string
  isActive: boolean
}

export interface ConnectionCreate {
  name: string
  url: string
  username: string
  password: string
}

export interface ServerInfo {
  GeoServerVersion: string
  GeoServerBuild: string
  GeoServerRevision: string
  GeoToolsVersion: string
  GeoWebCacheVersion: string
}

export interface TestConnectionResult {
  success: boolean
  message: string
  info?: ServerInfo
}

// Workspace types
export interface Workspace {
  name: string
  href?: string
  isolated?: boolean
}

export interface WorkspaceConfig {
  name: string
  isolated: boolean
  default: boolean
  enabled: boolean
  wmtsEnabled: boolean
  wmsEnabled: boolean
  wcsEnabled: boolean
  wpsEnabled: boolean
  wfsEnabled: boolean
}

// Store types
export interface DataStore {
  name: string
  type?: string
  enabled: boolean
  workspace: string
  description: string
  connectionParameters: {
    entry: Array<{ '@key': string; '$': string }>
  }
}

export interface CoverageStore {
  name: string
  type?: string
  enabled: boolean
  workspace: string
  description?: string
}

export interface DataStoreCreate {
  name: string
  description?: string
  enabled?: boolean
  connectionParameters: Record<string, string>
}

export interface CoverageStoreCreate {
  name: string
  type: string
  url: string
}

// Layer types
export interface Layer {
  name: string
  workspace: string
  store?: string
  storeType?: string
  type?: string
  enabled: boolean
  advertised?: boolean
  queryable?: boolean
  defaultStyle?: string
}

export interface LayerUpdate {
  enabled: boolean
  advertised: boolean
  queryable: boolean
}

// Bounding Box type
export interface BoundingBox {
  minx: number
  miny: number
  maxx: number
  maxy: number
  crs?: string
}

// Metadata Link type
export interface MetadataLink {
  type: string
  metadataType: string
  content: string
}

// Comprehensive Layer Metadata
export interface LayerMetadata {
  name: string
  nativeName?: string
  workspace: string
  store: string
  storeType: 'datastore' | 'coveragestore'
  title?: string
  abstract?: string
  keywords?: string[]
  nativeCRS?: string
  srs?: string
  enabled: boolean
  advertised: boolean
  queryable: boolean
  nativeBoundingBox?: BoundingBox
  latLonBoundingBox?: BoundingBox
  attributionTitle?: string
  attributionHref?: string
  attributionLogo?: string
  metadataLinks?: MetadataLink[]
  defaultStyle?: string
  maxFeatures?: number
  numDecimals?: number
}

// Layer Metadata Update Request
export interface LayerMetadataUpdate {
  title?: string
  abstract?: string
  keywords?: string[]
  srs?: string
  enabled?: boolean
  advertised?: boolean
  queryable?: boolean
  attributionTitle?: string
  attributionHref?: string
  metadataLinks?: MetadataLink[]
}

// Style types
export interface Style {
  name: string
  workspace: string
  format?: string
}

// Layer Group types
export interface LayerGroup {
  name: string
  workspace: string
  mode?: string
}

export interface LayerGroupCreate {
  name: string
  title?: string
  mode?: 'SINGLE' | 'NAMED' | 'CONTAINER' | 'EO'
  layers: string[] // Layer names in workspace:layer format
}

export interface LayerGroupDetails {
  name: string
  workspace: string
  mode: string
  title?: string
  abstract?: string
  layers: LayerGroupItem[]
  bounds?: Bounds
  enabled: boolean
  advertised: boolean
}

export interface LayerGroupItem {
  type: string // 'layer' or 'layerGroup'
  name: string
  styleName?: string
}

export interface Bounds {
  minX: number
  minY: number
  maxX: number
  maxY: number
  crs: string
}

export interface LayerGroupUpdate {
  title?: string
  mode?: string
  layers?: string[]
  enabled?: boolean
}

// Feature Type and Coverage
export interface FeatureType {
  name: string
  workspace: string
  store: string
}

export interface Coverage {
  name: string
  workspace: string
  store: string
}

// Upload types
export interface UploadResult {
  success: boolean
  message: string
  storeName?: string
  storeType?: string
  published?: boolean
  path?: string
  filename?: string
  fileSize?: number
  sessionId?: string
}

// Preview types
export interface PreviewRequest {
  connId: string
  workspace: string
  layerName: string
  storeName?: string
  storeType?: string
  layerType?: string // 'vector', 'raster', or 'group'
  useCache?: boolean // If true, use WMTS (cached tiles) instead of WMS
  gridSet?: string // WMTS grid set (e.g., "EPSG:900913", "EPSG:4326")
  tileFormat?: string // WMTS tile format (e.g., "image/png")
}

// Tree node types for UI
export type NodeType =
  | 'root'
  | 'cloudbench'     // Application root: "Kartoza CloudBench"
  | 'geoserver'      // "GeoServer" container
  | 'postgresql'     // "PostgreSQL" container
  | 's3storage'      // "S3 Storage" container
  | 'qgisprojects'   // "QGIS Projects" container
  | 'geonode'        // "GeoNode" container
  | 'iceberg'        // "Apache Iceberg" container
  | 'qfieldcloud'    // "QFieldCloud" container
  | 'connection'     // GeoServer connection
  | 'pgservice'      // pg_service.conf entry
  | 'pgschema'       // PostgreSQL schema
  | 'pgtable'        // Database table
  | 'pgview'         // Database view
  | 'pgcolumn'       // Table column
  | 's3connection'   // S3 storage connection
  | 's3bucket'       // S3 bucket
  | 's3folder'       // Virtual folder (prefix) in S3
  | 's3object'       // S3 object (file)
  | 'qgisproject'    // QGIS project file (.qgs, .qgz)
  | 'geonodeconnection'   // GeoNode connection
  | 'geonodedatasets'     // GeoNode datasets container
  | 'geonodemaps'         // GeoNode maps container
  | 'geonodedocuments'    // GeoNode documents container
  | 'geonodegeostories'   // GeoNode geostories container
  | 'geonodedashboards'   // GeoNode dashboards container
  | 'geonodedataset'      // Single GeoNode dataset
  | 'geonodemap'          // Single GeoNode map
  | 'geonodedocument'     // Single GeoNode document
  | 'geonodegeostory'     // Single GeoNode geostory
  | 'geonodedashboard'    // Single GeoNode dashboard
  | 'geonoderemoteservices' // GeoNode remote services container
  | 'geonoderemoteservice'  // Single GeoNode remote service
  | 'icebergconnection'   // Iceberg catalog connection
  | 'icebergnamespace'    // Iceberg namespace (database)
  | 'icebergtable'        // Iceberg table
  | 'qfieldcloudconnection'    // QFieldCloud connection
  | 'qfieldcloudprojects'      // QFieldCloud projects container
  | 'qfieldcloudproject'       // Single QFieldCloud project
  | 'qfieldcloudfiles'         // QFieldCloud files container
  | 'qfieldcloudfile'          // Single project file
  | 'qfieldcloudjobs'          // QFieldCloud jobs container
  | 'qfieldcloudjob'           // Single job
  | 'qfieldcloudcollaborators' // QFieldCloud collaborators container
  | 'qfieldcloudcollaborator'  // Single collaborator
  | 'qfieldclouddeltas'        // QFieldCloud deltas container
  | 'merginmaps'          // "Mergin Maps" container
  | 'merginmapsconnection' // Mergin Maps server connection
  | 'merginmapsproject'   // Mergin Maps project
  | 'workspace'
  | 'datastores'
  | 'coveragestores'
  | 'datastore'
  | 'coveragestore'
  | 'layers'
  | 'layer'
  | 'styles'
  | 'style'
  | 'layergroups'
  | 'layergroup'

export interface TreeNode {
  id: string
  name: string
  type: NodeType
  connectionId?: string
  workspace?: string
  storeName?: string
  storeType?: string
  children?: TreeNode[]
  isLoading?: boolean
  isLoaded?: boolean
  hasError?: boolean
  errorMsg?: string
  enabled?: boolean
  // PostgreSQL-specific fields
  serviceName?: string
  schemaName?: string
  tableName?: string
  isParsed?: boolean
  dataType?: string
  // S3-specific fields
  s3ConnectionId?: string
  s3Bucket?: string
  s3Key?: string
  s3Size?: number
  s3ContentType?: string
  s3IsFolder?: boolean
  // QGIS-specific fields
  qgisProjectId?: string
  qgisProjectPath?: string
  // GeoNode-specific fields
  geonodeConnectionId?: string
  geonodeResourcePk?: number
  geonodeResourceUuid?: string
  geonodeResourceType?: string
  geonodeSubtype?: string // vector, raster…: which download formats apply
  geonodeThumbnailUrl?: string
  geonodeDetailUrl?: string
  geonodeAlternate?: string // For datasets: workspace:layer_name format
  geonodeUrl?: string // Base URL of the GeoNode instance
  geonodeBounds?: number[] // [west, south, east, north] in lon/lat
  // Iceberg-specific fields
  icebergConnectionId?: string
  icebergNamespace?: string
  icebergTableName?: string
  icebergHasGeometry?: boolean
  icebergGeometryColumns?: string[]
  icebergRowCount?: number
  icebergSnapshotCount?: number
  // QFieldCloud-specific fields
  qfieldcloudConnectionId?: string
  qfieldcloudProjectId?: string
  qfieldcloudFilename?: string
  qfieldcloudJobId?: string
  qfieldcloudUsername?: string
  // Mergin Maps-specific fields
  merginMapsConnectionId?: string
  merginMapsNamespace?: string
  merginMapsProjectName?: string
}

// GeoWebCache (GWC) types
export interface GWCLayer {
  name: string
  enabled: boolean
  gridSubsets?: string[]
  mimeFormats?: string[]
}

export interface GWCSeedRequest {
  gridSetId: string
  zoomStart: number
  zoomStop: number
  format: string
  type: 'seed' | 'reseed' | 'truncate'
  threadCount: number
  bounds?: GWCBounds
}

export interface GWCBounds {
  minX: number
  minY: number
  maxX: number
  maxY: number
  srs: string
}

export interface GWCSeedTask {
  id: number
  tilesDone: number
  tilesTotal: number
  timeRemaining: number
  status: 'Pending' | 'Running' | 'Done' | 'Aborted' | 'Unknown'
  layerName: string
  progress: number // 0-100
}

export interface GWCGridSet {
  name: string
  srs?: string
  tileWidth?: number
  tileHeight?: number
  minX?: number
  minY?: number
  maxX?: number
  maxY?: number
}

export interface GWCDiskQuota {
  enabled: boolean
  diskBlockSize: number
  cacheCleanUpFrequency: number
  maxConcurrentCleanUps: number
  globalQuota?: string
}

// GeoServer Contact/Settings types
export interface GeoServerContact {
  contactPerson?: string
  contactPosition?: string
  contactOrganization?: string
  addressType?: string
  address?: string
  addressCity?: string
  addressState?: string
  addressPostalCode?: string
  addressCountry?: string
  contactVoice?: string
  contactFacsimile?: string
  contactEmail?: string
  onlineResource?: string
  welcome?: string
}

// Sync types
export type DataStoreSyncStrategy = 'same_connection' | 'geopackage_copy' | 'skip'

export interface SyncOptions {
  workspaces: boolean
  datastores: boolean
  coveragestores: boolean
  layers: boolean
  styles: boolean
  layergroups: boolean
  workspace_filter?: string[]
  datastore_strategy?: DataStoreSyncStrategy
}

export interface SyncConfiguration {
  id: string
  name: string
  source_id: string
  destination_ids: string[]
  options: SyncOptions
  created_at: string
  last_synced_at?: string
}

export interface SyncTask {
  id: string
  configId: string
  sourceId: string
  destId: string
  status: 'running' | 'completed' | 'failed' | 'stopped'
  progress: number
  currentItem: string
  itemsTotal: number
  itemsDone: number
  itemsSkipped: number
  itemsFailed: number
  startedAt: string
  completedAt?: string
  error?: string
  log: string[]
}

export interface StartSyncRequest {
  configId?: string
  sourceId?: string
  destinationIds?: string[]
  options?: SyncOptions
}

// Dashboard types
export interface ServerStatus {
  connectionId: string
  connectionName: string
  url: string
  online: boolean
  responseTimeMs: number
  memoryUsed: number
  memoryFree: number
  memoryTotal: number
  memoryUsedPct: number
  cpuLoad: number
  workspaceCount: number
  layerCount: number
  dataStoreCount: number
  coverageCount: number
  styleCount: number
  error?: string
  geoserverVersion?: string
}

export interface DashboardData {
  servers: ServerStatus[]
  onlineCount: number
  offlineCount: number
  totalLayers: number
  totalStores: number
  alertServers: ServerStatus[]
  pingIntervalSecs: number // Dashboard refresh interval from settings
}

// ============================================================================
// S3 Storage Types
// ============================================================================

// S3 Connection configuration — scoped to exactly one bucket.
// The API never echoes back accessKey/secretKey (write-only, for security).
export interface S3Connection {
  id: string
  name: string
  endpoint: string
  bucket: string
  region?: string
  useSSL: boolean
  pathStyle: boolean
  // Published as the host contact in this bucket's Portolan catalog; blank
  // means the server-wide default (PORTOLAN_HOST_EMAIL).
  contactEmail?: string
  // Published as the host name; blank means the server-wide default.
  organisationName?: string
}

export interface S3ConnectionCreate {
  name: string
  endpoint: string
  bucket: string
  accessKey: string
  secretKey: string
  region?: string
  useSSL: boolean
  pathStyle: boolean
  contactEmail?: string
  organisationName?: string
}

// Testing an edited connection may omit the keys; the backend then uses the
// ones saved on connectionId.
export type S3ConnectionTestRequest = Omit<S3ConnectionCreate, 'accessKey' | 'secretKey'> &
  Partial<Pick<S3ConnectionCreate, 'accessKey' | 'secretKey'>> & { connectionId?: string }

export interface S3ConnectionTestResult {
  success: boolean
  message: string
}

// S3 Object
export interface S3Object {
  key: string
  size: number
  lastModified: string
  contentType?: string
  isFolder: boolean
  etag?: string
}

// Cloud-native format types
export type CloudNativeFormat = 'cog' | 'copc' | 'geoparquet' | 'parquet' | 'unknown'

// Conversion job status
export type ConversionJobStatus =
  | 'pending'
  // A GeoPackage's layers/raster tables are being read on CloudNativeGIS,
  // for the upload dialog's picker; lands back on 'pending' once done.
  | 'inspecting'
  | 'provisioning'
  | 'pushing'
  | 'polling'
  | 'verifying'
  | 'publishing'
  // Finished; its on-demand server is being deleted before it's completed/failed.
  | 'deprovisioning'
  // Asked to stop; ends 'cancelled' once it has.
  | 'cancelling'
  | 'completed'
  | 'failed'
  | 'cancelled'

// Conversion job
export interface ConversionJob {
  id: string
  // The S3 connection it uploads to/from — lets a GeoPackage awaiting layer
  // selection be reopened in the right connection's upload dialog.
  connectionId?: string | null
  // A GeoPackage sitting on 'pending' with its layers already read: nothing
  // is running it, but its on-demand server is kept, waiting for the Jobs
  // panel (or the upload dialog, if still open) to let the layers be picked.
  awaitingLayerSelection?: boolean
  sourcePath: string
  // Null when the job produced multiple files (e.g. one PMTiles per
  // GeoPackage vector layer) — see outputPaths for the full list.
  outputPath: string | null
  outputPaths?: string[]
  // GeoPackage -> pmtiles jobs only: the vector layers being converted, in
  // the order cng-lite processes them.
  layers?: string[] | null
  // What CloudNativeGIS found in a GeoPackage, once inspected - for the
  // upload dialog's picker. Null until inspection has finished.
  inspection?: {
    layers: { name: string; geometryType: string; featureCount: number }[]
    rasterTables: { name: string }[]
  } | null
  // The layers/tables CloudNativeGIS couldn't convert, and why (known once
  // it has finished converting; the job itself still completes).
  skipped?: { name: string; error: string }[]
  sourceFormat: string
  targetFormat: string
  status: ConversionJobStatus
  progress: number
  message: string
  error?: string
  startedAt: string
  completedAt?: string
  inputSize: number
  outputSize?: number
  // On-demand CloudNativeGIS: the server it runs (or ran) on.
  server?: CloudNativeGISInstanceServer | null
}

// Conversion tool info
export interface ConversionToolInfo {
  available: boolean
  version?: string
  tool: string
  formats?: string[]
  error?: string
  // CloudNativeGIS only: whether each conversion gets its own server
  // (started by GeoHosting), and the server types it may start as.
  onDemand?: boolean
  servers?: CloudNativeGISServerType[]
  // On demand: GeoHosting's page of the user's servers ("Server on
  // Demand"), where a server kept running is deleted.
  serversUrl?: string
}

// A server type GeoHosting may start an on-demand CloudNativeGIS server as.
export interface CloudNativeGISServerType {
  // GeoHosting's server type id: what a conversion's server is started as.
  // Not its type name: CloudBench doesn't pass it on.
  id: number
  location: string
  specifications: Record<string, unknown>
  // As GeoHosting shows it, e.g. "fsn1 · 2 vCPU / 4 GB · 40 GB disk".
  label: string
  currency: string
  // Per hour, excluding VAT, as a decimal string.
  price: string
  // Whether it's in stock in its location right now.
  available?: boolean | null
}

// One of the user's running on-demand CloudNativeGIS servers (GeoHosting's)
// a conversion can run on.
export interface CloudNativeGISInstanceServer {
  instanceId: string
  // Only provisioning/ready ones are listed to run a conversion on; a
  // job's server can be any.
  status: 'provisioning' | 'ready' | 'deleting' | 'deleted' | 'failed'
  // Deleted once the job it was started for is done: can't run another.
  autoDestroy: boolean
  // The CloudNativeGISServerType it was started as.
  typeId: number | null
  specification: Record<string, unknown> | null
  // That type as GeoHosting shows it, e.g. "fsn1 · 2 vCPU / 4 GB · 40 GB disk".
  label: string
  created: string | null
  // How many conversions have run on it.
  jobs: number
}

export interface ConversionToolStatus {
  gdal?: ConversionToolInfo
  pdal?: ConversionToolInfo
  ogr2ogr?: ConversionToolInfo
  cloudnativegis?: ConversionToolInfo
}

// S3 Upload options
export interface S3UploadOptions {
  convert?: boolean // Whether to suggest/perform cloud-native conversion
  targetFormat?: 'cog' | 'copc' | 'geoparquet' | 'pmtiles'
}

// S3 Upload result
export interface S3UploadResult {
  success: boolean
  message: string
  key: string
  size: number
  conversionJobId?: string // If conversion was started
  // Every job started, in the order they run (a GeoPackage converted as both
  // vector layers and raster tables runs two); conversionJobId is the first.
  conversionJobIds?: string[]
}

// S3 Preview metadata for layer preview
export interface S3PreviewBounds {
  minX: number
  minY: number
  maxX: number
  maxY: number
}

export interface S3PreviewMetadata {
  format: string  // "cog", "copc", "geoparquet", "geojson", "geotiff", "parquet"
  previewType: string  // "raster", "pointcloud", "vector", "table"
  bounds?: S3PreviewBounds
  crs?: string
  size: number
  key: string
  proxyUrl: string  // URL to proxy through backend (not direct S3 access)
  geojsonUrl?: string  // URL to get GeoParquet as GeoJSON (for map preview)
  attributesUrl?: string  // URL to get attributes as JSON table (for table view)
  bandCount?: number  // Number of bands in raster (1 = potential DEM)
  featureCount?: number  // Number of features/rows
  fieldNames?: string[]  // Column names for table view
  metadata?: unknown
}

// S3 Attribute Table Response
export interface S3AttributeTableResponse {
  fields: string[]
  rows: Record<string, unknown>[]
  total: number
  limit: number
  offset: number
  hasMore: boolean
}

// ============================================================================
// DuckDB Query Types
// ============================================================================

// DuckDB column info
export interface DuckDBColumnInfo {
  name: string
  type: string
}

// DuckDB table metadata response
export interface DuckDBTableInfo {
  columns: DuckDBColumnInfo[]
  rowCount: number
  geometryColumn?: string
  bbox?: [number, number, number, number] // [minX, minY, maxX, maxY]
  sampleQueries?: string[]
}

// DuckDB query request
export interface DuckDBQueryRequest {
  sql: string
  limit?: number
  offset?: number
}

// DuckDB query response
export interface DuckDBQueryResponse {
  columns: string[]
  columnTypes?: string[]
  rows: Record<string, unknown>[]
  rowCount: number
  totalCount?: number
  hasMore: boolean
  geometryColumn?: string
  sql?: string
  error?: string
}

// ============================================================================
// QGIS Projects Types
// ============================================================================

// QGIS Project stored on the filesystem
export interface QGISProject {
  id: string
  name: string
  path: string         // Full path to .qgs or .qgz file
  title?: string       // Project title from metadata
  lastModified: string
  size: number
}

// QGIS Project create/add request
export interface QGISProjectCreate {
  name: string
  path: string
}

// QGIS Project render request (for qgis-js)
export interface QGISProjectRenderRequest {
  projectId: string
  srid: string
  extent: {
    xmin: number
    ymin: number
    xmax: number
    ymax: number
  }
  width: number
  height: number
  pixelRatio?: number
}

// ============================================================================
// GeoNode Types
// ============================================================================

export interface GeoNodeConnection {
  id: string
  name: string
  url: string
  username?: string
  has_token: boolean
  is_active: boolean
}

export interface GeoNodeConnectionCreate {
  name: string
  url: string
  username?: string
  password?: string
  token?: string
}

export interface GeoNodeTestResult {
  success: boolean
  error?: string
}

export interface GeoNodeOwner {
  pk: number
  username: string
  first_name?: string
  last_name?: string
}

export interface GeoNodeCategory {
  identifier: string
  gn_description?: string
}

export interface GeoNodeBBox {
  coords: number[]
  srid: string
}

export interface GeoNodeResource {
  pk: number
  uuid: string
  title: string
  abstract?: string
  resource_type: string
  subtype?: string
  owner: GeoNodeOwner
  category?: GeoNodeCategory
  date: string
  date_type: string
  created: string
  last_updated: string
  thumbnail_url?: string
  detail_url?: string
  featured: boolean
  is_published: boolean
  bbox_polygon?: GeoNodeBBox
  srid?: string
  ll_bbox_polygon?: GeoNodeBBox
  /** [west, south, east, north] in lon/lat, from CloudBench (empty if unknown). */
  ll_bbox?: number[]
  data?: Record<string, unknown>
}

export interface GeoNodeDataset extends GeoNodeResource {
  alternate?: string
  store?: string
  workspace?: string
}

export interface GeoNodeMap extends GeoNodeResource {
  data?: Record<string, unknown>
}

export interface GeoNodeDocument extends GeoNodeResource {
  doc_url?: string
  extension?: string
}

export interface GeoNodeGeoStory extends GeoNodeResource {
  data?: Record<string, unknown>
}

export interface GeoNodeDashboard extends GeoNodeResource {
  data?: Record<string, unknown>
}

export interface GeoNodeResourcesResponse {
  links: {
    next?: string
    previous?: string
  }
  page: number
  page_size: number
  total: number
  resources: GeoNodeResource[]
}

export interface GeoNodeDatasetsResponse {
  links: {
    next?: string
    previous?: string
  }
  page: number
  page_size: number
  total: number
  datasets: GeoNodeDataset[]
}

export interface GeoNodeMapsResponse {
  links: {
    next?: string
    previous?: string
  }
  page: number
  page_size: number
  total: number
  maps: GeoNodeMap[]
}

export interface GeoNodeDocumentsResponse {
  links: {
    next?: string
    previous?: string
  }
  page: number
  page_size: number
  total: number
  documents: GeoNodeDocument[]
}

export interface GeoNodeGeoStoriesResponse {
  links: {
    next?: string
    previous?: string
  }
  page: number
  page_size: number
  total: number
  geostories: GeoNodeGeoStory[]
}

export interface GeoNodeDashboardsResponse {
  links: {
    next?: string
    previous?: string
  }
  page: number
  page_size: number
  total: number
  dashboards: GeoNodeDashboard[]
}

export interface GeoNodeRemoteService {
  id: number
  name: string
  baseUrl: string
  type: string
  method: string
}

export interface GeoNodeRemoteServicesResponse {
  services: GeoNodeRemoteService[]
}

export interface GeoNodeHarvestResource {
  id: string
  name: string
  title: string
  abstract: string
  type: string
}

export interface GeoNodeHarvestResourcesResponse {
  resources: GeoNodeHarvestResource[]
}

// ============================================================================
// Apache Iceberg Types
// ============================================================================

// Iceberg Catalog Connection
export interface IcebergConnection {
  id: string
  name: string
  url: string
  prefix?: string
  s3Endpoint?: string
  accessKey?: string
  region?: string
  jupyterUrl?: string
  isActive: boolean
}

export interface IcebergConnectionCreate {
  name: string
  url: string
  prefix?: string
  s3Endpoint?: string
  accessKey?: string
  secretKey?: string
  region?: string
  jupyterUrl?: string
}

export interface IcebergTestResult {
  success: boolean
  message: string
  namespaceCount?: number
  defaults?: Record<string, string>
}

// Iceberg Namespace (similar to a database/schema)
export interface IcebergNamespace {
  name: string
  path: string[]
  properties?: Record<string, string>
}

// Iceberg Table
export interface IcebergTable {
  namespace: string
  name: string
  location?: string
  formatVersion?: number
  rowCount?: number
  snapshotCount?: number
  lastUpdatedMs?: number
  hasGeometry?: boolean
  geometryColumns?: string[]
}

// Iceberg Table Schema
export interface IcebergField {
  id: number
  name: string
  type: string
  required: boolean
  doc?: string
}

export interface IcebergSchema {
  schemaId: number
  type: string
  fields: IcebergField[]
}

// Iceberg Snapshot (table version)
export interface IcebergSnapshot {
  snapshotId: number
  sequenceNumber: number
  timestampMs: number
  summary?: Record<string, string>
  parentId?: number
}


// ============================================================================
// QFieldCloud Types
// ============================================================================

export interface QFieldCloudConnection {
  id: string
  name: string
  url: string
  username?: string
  has_token: boolean
  is_active: boolean
}

export interface QFieldCloudConnectionCreate {
  name: string
  url?: string
  username?: string
  password?: string
  token?: string
}

export interface QFieldCloudTestResult {
  success: boolean
  error?: string
}

export interface QFieldCloudProject {
  id: string
  name: string
  owner: string
  description: string
  is_public: boolean
  can_repackage: boolean
  needs_repackaging: boolean
  file_storage_bytes: number
  status: string
  last_packaged_at?: string
  data_last_packaged_at?: string
}

export interface QFieldCloudProjectCreate {
  name: string
  description?: string
  is_public?: boolean
}

export interface QFieldCloudProjectUpdate {
  name?: string
  description?: string
  is_public?: boolean
}

export interface QFieldCloudFile {
  name: string
  size: number
  sha256: string
  last_modified: string
  is_packaging_file: boolean
  versions_count: number
}

export interface QFieldCloudJob {
  id: string
  project_id: string
  type: string
  status: string
  output?: string
  feedback?: string
  created_at: string
  updated_at: string
  finished_at?: string
}

export interface QFieldCloudJobCreate {
  type: string
}

export interface QFieldCloudCollaborator {
  collaborator: string
  role: string
  project_id?: string
}

export interface QFieldCloudCollaboratorCreate {
  collaborator: string
  role: string
}

export interface QFieldCloudDelta {
  id: string
  project_id: string
  client_id: string
  status: string
  output?: string
  created_at: string
  updated_at: string
}

// ============================================================================
// Mergin Maps Types
// ============================================================================

export interface MerginMapsConnection {
  id: string
  name: string
  url: string
  username?: string
  has_token: boolean
  is_active: boolean
}

export interface MerginMapsConnectionCreate {
  name: string
  url?: string
  username?: string
  password?: string
  token?: string
}

export interface MerginMapsTestResult {
  success: boolean
  error?: string
}

export interface MerginMapsProject {
  id?: string
  namespace: string
  name: string
  version?: string
  created?: string
  updated?: string
  disk_usage?: number
  tags?: string[]
  public?: boolean
}

export interface MerginMapsProjectsResponse {
  projects: MerginMapsProject[]
  count: number
}
