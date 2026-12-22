/**
 * S3 Storage API
 */

import { API_BASE, handleResponse, setAuthHeader } from './common'
import type {
  S3Connection,
  S3ConnectionCreate,
  S3ConnectionTestRequest,
  S3ConnectionTestResult,
  S3Object,
  S3UploadResult,
  S3PreviewMetadata,
  S3AttributeTableResponse,
  DuckDBTableInfo,
  DuckDBQueryRequest,
  DuckDBQueryResponse,
  CloudNativeGISInstanceServer,
} from '../types'

// S3 Connection API — each connection is scoped to exactly one bucket
export async function getS3Connections(): Promise<S3Connection[]> {
  const response = await fetch(`${API_BASE}/s3/connections`)
  return handleResponse<S3Connection[]>(response)
}

// The server's PORTOLAN_HOST_NAME, used by connections without their own.
export async function getDefaultOrganisationName(): Promise<string> {
  const response = await fetch(`${API_BASE}/settings/`)
  const data = await handleResponse<{ defaultOrganisationName: string }>(response)
  return data.defaultOrganisationName
}

export async function getS3Connection(id: string): Promise<S3Connection> {
  const response = await fetch(`${API_BASE}/s3/connections/${id}`)
  const data = await handleResponse<{ connection: S3Connection }>(response)
  return data.connection
}

export async function createS3Connection(conn: S3ConnectionCreate): Promise<Pick<S3Connection, 'id' | 'name' | 'endpoint' | 'bucket'>> {
  const response = await fetch(`${API_BASE}/s3/connections`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(conn),
  })
  return handleResponse(response)
}

export async function updateS3Connection(id: string, conn: Partial<S3ConnectionCreate>): Promise<void> {
  const response = await fetch(`${API_BASE}/s3/connections/${id}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(conn),
  })
  await handleResponse(response)
}

export async function deleteS3Connection(id: string): Promise<void> {
  const response = await fetch(`${API_BASE}/s3/connections/${id}`, {
    method: 'DELETE',
  })
  return handleResponse<void>(response)
}

export async function testS3Connection(id: string): Promise<S3ConnectionTestResult> {
  const response = await fetch(`${API_BASE}/s3/connections/${id}/test`, {
    method: 'POST',
  })
  return handleResponse<S3ConnectionTestResult>(response)
}

export async function testS3ConnectionDirect(conn: S3ConnectionTestRequest): Promise<S3ConnectionTestResult> {
  const response = await fetch(`${API_BASE}/s3/connections/test`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(conn),
  })
  return handleResponse<S3ConnectionTestResult>(response)
}

// S3 Object API
interface S3ObjectListResponse {
  objects: Array<{
    key: string
    size: number
    lastModified: string
    etag?: string
    storageClass?: string
    isDirectory?: boolean
  }>
  prefixes: string[]
  isTruncated?: boolean
  nextContinuationToken?: string
}

export async function getS3Objects(connectionId: string, prefix = ''): Promise<S3Object[]> {
  const folders: S3Object[] = []
  const files: S3Object[] = []
  let continuationToken: string | undefined
  do {
    const params = new URLSearchParams()
    if (prefix) params.set('prefix', prefix)
    if (continuationToken) params.set('continuationToken', continuationToken)
    const query = params.toString()
    const response = await fetch(`${API_BASE}/s3/objects/${connectionId}${query ? `?${query}` : ''}`)
    const data = await handleResponse<S3ObjectListResponse>(response)

    for (const prefixKey of data.prefixes) {
      folders.push({ key: prefixKey, size: 0, lastModified: '', isFolder: true })
    }
    for (const obj of data.objects) {
      files.push({ key: obj.key, size: obj.size, lastModified: obj.lastModified, etag: obj.etag, isFolder: false })
    }
    continuationToken = data.isTruncated ? data.nextContinuationToken : undefined
  } while (continuationToken)
  return [...folders, ...files]
}

export async function deleteS3Object(connectionId: string, key: string): Promise<void> {
  const response = await fetch(
    `${API_BASE}/s3/objects/${connectionId}/${encodeURIComponent(key)}`,
    { method: 'DELETE' }
  )
  return handleResponse<void>(response)
}

// S3 Preview API
export async function getS3PreviewMetadata(connectionId: string, key: string): Promise<S3PreviewMetadata> {
  const response = await fetch(
    `${API_BASE}/s3/preview/${connectionId}/${encodeURIComponent(key)}`
  )
  return handleResponse<S3PreviewMetadata>(response)
}

export async function getS3Attributes(
  connectionId: string,
  key: string,
  limit = 100,
  offset = 0
): Promise<S3AttributeTableResponse> {
  const response = await fetch(
    `${API_BASE}/s3/attributes/${connectionId}?key=${encodeURIComponent(key)}&limit=${limit}&offset=${offset}`
  )
  return handleResponse<S3AttributeTableResponse>(response)
}

// DuckDB Query API for S3 Parquet files
export async function getS3DuckDBTableInfo(connectionId: string, key: string): Promise<DuckDBTableInfo> {
  const response = await fetch(
    `${API_BASE}/s3/duckdb/${connectionId}?key=${encodeURIComponent(key)}`
  )
  return handleResponse<DuckDBTableInfo>(response)
}

export async function executeS3DuckDBQuery(
  connectionId: string,
  key: string,
  query: DuckDBQueryRequest
): Promise<DuckDBQueryResponse> {
  const response = await fetch(
    `${API_BASE}/s3/duckdb/${connectionId}?key=${encodeURIComponent(key)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(query),
    }
  )
  return handleResponse<DuckDBQueryResponse>(response)
}

export async function executeS3DuckDBQueryAsGeoJSON(
  connectionId: string,
  key: string,
  query: DuckDBQueryRequest
): Promise<GeoJSON.FeatureCollection> {
  const response = await fetch(
    `${API_BASE}/s3/duckdb/geojson/${connectionId}?key=${encodeURIComponent(key)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(query),
    }
  )
  return handleResponse<GeoJSON.FeatureCollection>(response)
}

// Upload a file to S3 with progress tracking
export async function uploadToS3(
  connectionId: string,
  file: File,
  key?: string,
  convert?: boolean,
  targetFormat?: string,
  onProgress?: (progress: number) => void,
  subfolder?: boolean,
  prefix?: string,
  companionFiles: File[] = [],
  license?: string,
  // Terms of an "other" license (sent as the collection's rel=license link).
  licenseUrl?: string,
  // Confirmed replacing the layer (or GeoPackage layer group) folder the
  // conversion publishes into; without it an existing folder is a 409.
  replace?: boolean,
  // On-demand CloudNativeGIS: the server type (tools' cloudnativegis.servers
  // id) the conversion's server is started as. Required there.
  serverTypeId?: number,
  // On-demand CloudNativeGIS: whether the server is deleted once the
  // conversion is done (the default), or kept running.
  autoDestroy?: boolean,
  // On-demand CloudNativeGIS: one of getConversionServers' instanceIds to
  // run on, instead of a new server (serverTypeId/autoDestroy).
  instanceServerId?: string
): Promise<S3UploadResult> {
  const formData = new FormData()
  formData.append('file', file)
  companionFiles.forEach((component) => formData.append('companions', component))
  if (key) {
    formData.append('key', key)
  }
  if (convert !== undefined) {
    formData.append('convert', convert.toString())
  }
  if (targetFormat) {
    formData.append('targetFormat', targetFormat)
  }
  if (subfolder !== undefined) {
    formData.append('subfolder', subfolder.toString())
  }
  if (prefix) {
    formData.append('prefix', prefix)
  }
  if (license) {
    formData.append('license', license)
  }
  if (licenseUrl) {
    formData.append('licenseUrl', licenseUrl)
  }
  if (replace) {
    formData.append('replace', 'true')
  }
  if (serverTypeId !== undefined) {
    formData.append('serverTypeId', String(serverTypeId))
  }
  if (autoDestroy !== undefined) {
    formData.append('autoDestroy', String(autoDestroy))
  }
  if (instanceServerId) {
    formData.append('instanceServerId', instanceServerId)
  }

  return postWithProgress(`${API_BASE}/s3/upload/${encodeURIComponent(connectionId)}`, formData, onProgress)
}

// POSTs a multipart upload, reporting how much has been sent (fetch can't).
function postWithProgress(
  url: string,
  formData: FormData,
  onProgress?: (progress: number) => void
): Promise<S3UploadResult> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()

    xhr.upload.addEventListener('progress', (event) => {
      if (event.lengthComputable && onProgress) {
        const progress = Math.round((event.loaded / event.total) * 100)
        onProgress(progress)
      }
    })

    xhr.addEventListener('load', () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(JSON.parse(xhr.responseText))
      } else {
        reject(new Error(JSON.parse(xhr.responseText).error || 'Upload failed'))
      }
    })

    xhr.addEventListener('error', () => {
      reject(new Error('Network error'))
    })

    xhr.open('POST', url)
    setAuthHeader(xhr)
    xhr.send(formData)
  })
}

// On-demand CloudNativeGIS: the user's running servers a conversion can run
// on, as GeoHosting has them now. The autoDestroy ones can't be picked.
export async function getConversionServers(): Promise<CloudNativeGISInstanceServer[]> {
  const response = await fetch(`${API_BASE}/s3/conversion/servers`)
  const result = await handleResponse<{ servers: CloudNativeGISInstanceServer[] }>(response)
  return result.servers
}

// Uploads several GeoTIFFs to publish as one mosaic: a collection with a STAC
// item per tile, a merged web mosaic and a VRT (see apps.s3.mosaic). The tiles
// must share CRS, bands, data types and nodata; the upload is refused (400)
// naming the odd one out if they don't.
export async function uploadMosaic(
  connectionId: string,
  files: File[],
  name: string,
  prefix: string,
  onProgress?: (progress: number) => void,
  license?: string,
  licenseUrl?: string,
  replace?: boolean,
  serverTypeId?: number,
  autoDestroy?: boolean,
  instanceServerId?: string
): Promise<S3UploadResult> {
  const formData = new FormData()
  files.forEach((file) => formData.append('files', file))
  formData.append('name', name)
  if (prefix) formData.append('prefix', prefix)
  if (license) formData.append('license', license)
  if (licenseUrl) formData.append('licenseUrl', licenseUrl)
  if (replace) formData.append('replace', 'true')
  if (serverTypeId !== undefined) formData.append('serverTypeId', String(serverTypeId))
  if (autoDestroy !== undefined) formData.append('autoDestroy', String(autoDestroy))
  if (instanceServerId) formData.append('instanceServerId', instanceServerId)
  return postWithProgress(`${API_BASE}/s3/mosaic/${encodeURIComponent(connectionId)}`, formData, onProgress)
}

export interface GeoPackageLayer {
  name: string
  geometryType: string
  featureCount: number
}

export interface GeoPackageRasterTable {
  name: string
}

// Stage a GeoPackage upload and start reading its contents — vector layers
// (name/geometry/feature count) and raster tables (name only) — on
// CloudNativeGIS. Asynchronous: poll the returned job (getConversionJob)
// until its `inspection` is set, same as a real conversion's progress.
export async function inspectGeoPackage(
  connectionId: string,
  file: File,
  key?: string,
  license?: string,
  licenseUrl?: string,
  replace?: boolean,
  serverTypeId?: number,
  autoDestroy?: boolean,
  instanceServerId?: string
): Promise<{ jobId: string; key: string }> {
  const formData = new FormData()
  formData.append('file', file)
  if (key) formData.append('key', key)
  if (license) formData.append('license', license)
  if (licenseUrl) formData.append('licenseUrl', licenseUrl)
  if (replace) formData.append('replace', 'true')
  if (serverTypeId !== undefined) formData.append('serverTypeId', String(serverTypeId))
  if (autoDestroy !== undefined) formData.append('autoDestroy', String(autoDestroy))
  if (instanceServerId) formData.append('instanceServerId', instanceServerId)
  const response = await fetch(
    `${API_BASE}/s3/gpkg/inspect/${encodeURIComponent(connectionId)}`,
    { method: 'POST', body: formData }
  )
  return handleResponse(response)
}

export async function completeGeoPackageInspection(
  sessionId: string,
  connectionId: string,
  key?: string,
  license?: string,
  licenseUrl?: string,
  replace?: boolean,
  serverTypeId?: number,
  autoDestroy?: boolean,
  instanceServerId?: string
): Promise<{ jobId: string; key: string }> {
  const response = await fetch(
    `${API_BASE}/s3/gpkg/inspect-complete/${encodeURIComponent(connectionId)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        sessionId,
        key,
        license,
        licenseUrl,
        replace,
        serverTypeId,
        autoDestroy,
        instanceServerId,
      }),
    }
  )
  return handleResponse(response)
}

// Convert an inspected GeoPackage's chosen vector layers (-> PMTiles +
// GeoParquet) and raster tables (-> COG) together, into one layer group.
// Both kinds start their own job, run one after the other: see
// conversionJobIds in the result.
export async function convertGeoPackage(
  jobId: string,
  layers: string[],
  tables: string[]
): Promise<S3UploadResult> {
  const response = await fetch(`${API_BASE}/s3/gpkg/convert/${encodeURIComponent(jobId)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ layers, tables }),
  })
  return handleResponse<S3UploadResult>(response)
}

// Cancel a previously-inspected GeoPackage job, removing its staged S3 upload.
export async function cancelGeoPackageInspection(jobId: string): Promise<void> {
  const response = await fetch(`${API_BASE}/s3/gpkg/convert/${encodeURIComponent(jobId)}`, {
    method: 'DELETE',
  })
  await handleResponse<void>(response)
}

// Same-origin proxy URL for an S3 object, streamed through the API. Unlike a
// presigned URL (which points at the bucket's own origin and is blocked by
// CORS when fetched from the app), this can be fetched from the page.
export function getS3ProxyURL(connectionId: string, key: string): string {
  const encodedKey = key.split('/').map(encodeURIComponent).join('/')
  return `${API_BASE}/s3/proxy/${encodeURIComponent(connectionId)}/${encodedKey}`
}

// Get a presigned URL for an S3 object
export async function getS3PresignedURL(
  connectionId: string,
  key: string,
  expirationSeconds = 3600
): Promise<{ url: string }> {
  const response = await fetch(
    `${API_BASE}/s3/presigned/${connectionId}/${encodeURIComponent(key)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ expiration: expirationSeconds, method: 'get_object' }),
    }
  )
  return handleResponse<{ url: string }>(response)
}

// Backward compatibility aliases
export const getDuckDBTableInfo = getS3DuckDBTableInfo
export const executeDuckDBQuery = executeS3DuckDBQuery
export const executeDuckDBQueryAsGeoJSON = executeS3DuckDBQueryAsGeoJSON

// Portolan checksum verification: re-hash a published layer's files and
// compare them with the file:checksum/file:size in its collection.json.
export interface PortolanLayerRef {
  folder: string
  title: string
}

export interface PortolanFileCheck {
  name: string
  key: string
  status: 'ok' | 'mismatch' | 'missing'
  expectedChecksum?: string
  expectedSize?: number
  actualChecksum?: string
  actualSize?: number
}

export interface PortolanLayerCheck {
  folder: string
  title: string
  // unverifiable: published before checksums; unreadable: no valid collection.json
  status: 'ok' | 'mismatch' | 'unverifiable' | 'unreadable'
  files: PortolanFileCheck[]
}

export async function listPortolanLayers(connectionId: string): Promise<PortolanLayerRef[]> {
  const response = await fetch(`${API_BASE}/s3/portolan/layers/${encodeURIComponent(connectionId)}`)
  const data = await handleResponse<{ layers: PortolanLayerRef[] }>(response)
  return data.layers
}

// Record checksums for a layer published before they existed, from its files
// as they are now; the server refuses (409) if it already has checksums.
// Resolves to the layer's verification result afterwards.
export async function recordPortolanChecksums(connectionId: string, folder: string): Promise<PortolanLayerCheck> {
  const response = await fetch(`${API_BASE}/s3/portolan/record/${encodeURIComponent(connectionId)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ folder }),
  })
  return handleResponse<PortolanLayerCheck>(response)
}

export async function verifyPortolanLayer(connectionId: string, folder: string): Promise<PortolanLayerCheck> {
  const response = await fetch(`${API_BASE}/s3/portolan/verify/${encodeURIComponent(connectionId)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ folder }),
  })
  return handleResponse<PortolanLayerCheck>(response)
}

// Where a converted upload would be published, and whether that folder
// already holds a layer (or GeoPackage layer group) — asked before sending
// the file, so an overwrite can be confirmed first.
export interface PortolanTarget {
  folder: string
  exists: boolean
  kind: 'layer' | 'layer group'
}

export async function checkPortolanTarget(
  connectionId: string,
  filename: string,
  key?: string
): Promise<PortolanTarget> {
  const response = await fetch(`${API_BASE}/s3/portolan/target/${encodeURIComponent(connectionId)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ filename, key }),
  })
  return handleResponse<PortolanTarget>(response)
}
