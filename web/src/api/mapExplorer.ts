/**
 * Map Explorer API helpers.
 *
 * Talks to the real `/s3/objects/...` and `/s3/presigned/...` routes
 * directly (apps/s3/urls.py) rather than the connections/objects helpers
 * in ./s3, which target endpoints that don't exist on the backend.
 */

import { PMTiles } from 'pmtiles'
import { API_BASE, handleResponse } from './common'
import { getS3Connections, getS3ProxyURL, uploadToS3 } from './s3'
import { POINTS_ONLY, POLYGONS_ONLY } from '../utils/geometryFilters'

// What Map Explorer renders: vector/raster PMTiles, an EPSG:3857 COG, or a
// COPC point cloud (drawn by maplibre-gl-lidar).
export type LayerFormat = 'pmtiles' | 'cog' | 'copc'

export interface S3PmtilesObject {
  key: string
  size: number
  lastModified: string
}

interface RawS3Object {
  key: string
  size: number
  lastModified: string
  etag: string
  storageClass: string
  isDirectory: boolean
}

interface ListObjectsResult {
  objects: RawS3Object[]
  prefixes: string[]
  isTruncated: boolean
  nextContinuationToken?: string
}

function encodeKey(key: string): string {
  return key.split('/').map(encodeURIComponent).join('/')
}

const SOURCE_ARTIFACT_PATTERN = /\/sources\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\/[^/]+$/i

async function listObjectsByExtensions(
  connectionId: string,
  extensions: string[]
): Promise<S3PmtilesObject[]> {
  const found: S3PmtilesObject[] = []
  let continuationToken: string | undefined

  do {
    const params = new URLSearchParams({ delimiter: '', maxKeys: '1000' })
    if (continuationToken) params.set('continuationToken', continuationToken)

    const response = await fetch(`${API_BASE}/s3/objects/${encodeURIComponent(connectionId)}?${params}`)
    const data = await handleResponse<ListObjectsResult>(response)

    for (const obj of data.objects) {
      const lowerKey = obj.key.toLowerCase()
      if (extensions.some((ext) => lowerKey.endsWith(ext)) && !SOURCE_ARTIFACT_PATTERN.test(obj.key)) {
        found.push({ key: obj.key, size: obj.size, lastModified: obj.lastModified })
      }
    }

    continuationToken = data.isTruncated ? data.nextContinuationToken : undefined
  } while (continuationToken)

  return found
}

export async function listPmtilesObjects(connectionId: string): Promise<S3PmtilesObject[]> {
  return listObjectsByExtensions(connectionId, ['.pmtiles'])
}

export async function listCopcObjects(connectionId: string): Promise<S3PmtilesObject[]> {
  return listObjectsByExtensions(connectionId, ['.copc.laz'])
}

export async function listCogObjects(connectionId: string): Promise<S3PmtilesObject[]> {
  const objects = await listObjectsByExtensions(connectionId, ['.tif', '.tiff'])
  // maplibre-cog-protocol only renders Web Mercator COGs. cng-lite's COG
  // conversion always produces one of these ("_3857") alongside the
  // original-CRS file (see apps/s3/cog.py) — only offer that one here.
  return objects.filter((obj) => /_3857\.[^./]+$/i.test(obj.key))
}

export interface S3LayerCatalogEntry {
  connectionId: string
  connectionName: string
  bucketName: string
  key: string
  format: LayerFormat
}

export interface S3LayerCatalog {
  /** Whether any S3 connection is configured at all (independent of whether any hold layers). */
  hasConnections: boolean
  entries: S3LayerCatalogEntry[]
}

export interface LayerCollectionSummary {
  id: string
  connectionId: string
  bucket: string
  name: string
  sourceName: string
  itemCount: number
  createdAt: string
}

export interface LayerCollectionItem {
  name: string
  key: string
  format: LayerFormat
}

export interface LayerCollectionDetail extends LayerCollectionSummary {
  items: LayerCollectionItem[]
}

// Lists the current user's layer collections — one per GeoPackage published to
// a bucket (its Portolan sub-catalog), grouping every layer/table it produced.
export async function getLayerCollections(): Promise<LayerCollectionSummary[]> {
  const response = await fetch(`${API_BASE}/s3/collections`)
  return handleResponse(response)
}

export async function getLayerCollection(id: string): Promise<LayerCollectionDetail> {
  const response = await fetch(`${API_BASE}/s3/collections/${encodeURIComponent(id)}`)
  return handleResponse(response)
}

export interface CatalogueLayerEntry {
  kind: 'layer'
  name: string
  // The file Map Explorer renders: a PMTiles, or an EPSG:3857 COG.
  key: string
  format: LayerFormat
  folder: string
  thumbnailKey: string | null
  size: number | null
  updated: string | null
}

// A GeoPackage: its sub-catalog and the layers/tables published from it; or, with
// `dataset`, a bulk upload's raster dataset and its tiles.
export interface CatalogueGroupEntry {
  kind: 'group'
  dataset?: boolean
  id: string
  name: string
  folder: string
  sourceName: string
  sourceKey: string | null
  itemCount: number
  thumbnailKey: string | null
  updated: string
  layers: CatalogueLayerEntry[]
}

export type CatalogueEntry = CatalogueLayerEntry | CatalogueGroupEntry

export interface CatalogueConnection {
  connectionId: string
  connectionName: string
  bucket: string
  // False when the bucket has no catalog and its map-ready files were scanned instead.
  fromCatalog: boolean
  entries: CatalogueEntry[]
}

// Every S3 connection's layers and GeoPackages, in its catalog's hierarchy.
export async function getCatalogue(): Promise<CatalogueConnection[]> {
  const response = await fetch(`${API_BASE}/s3/catalogue`)
  return handleResponse(response)
}

// Walks every configured S3 connection (each scoped to one bucket)
export async function listAllLayerObjects(): Promise<S3LayerCatalog> {
  const connections = await getS3Connections().catch(() => [])
  const entries: S3LayerCatalogEntry[] = []

  for (const connection of connections) {
    try {
      const [pmtilesObjects, cogObjects, copcObjects] = await Promise.all([
        listPmtilesObjects(connection.id),
        listCogObjects(connection.id),
        listCopcObjects(connection.id),
      ])
      for (const obj of pmtilesObjects) {
        entries.push({
          connectionId: connection.id,
          connectionName: connection.name,
          bucketName: connection.bucket,
          key: obj.key,
          format: 'pmtiles',
        })
      }
      for (const obj of cogObjects) {
        entries.push({
          connectionId: connection.id,
          connectionName: connection.name,
          bucketName: connection.bucket,
          key: obj.key,
          format: 'cog',
        })
      }
      for (const obj of copcObjects) {
        entries.push({
          connectionId: connection.id,
          connectionName: connection.name,
          bucketName: connection.bucket,
          key: obj.key,
          format: 'copc',
        })
      }
    } catch {
      // A connection failing to list shouldn't block the rest of the catalog.
    }
  }

  return { hasConnections: connections.length > 0, entries }
}

// Every converted layer lives in its own folder alongside a styles/ folder
// holding its default MapLibre style (see apps.s3.portolan.finalize_layer on
// the backend) — the pmtiles file's parent directory is that layer folder.
export function styleKeyForPmtiles(pmtilesKey: string): string {
  const lastSlash = pmtilesKey.lastIndexOf('/')
  const folder = lastSlash >= 0 ? pmtilesKey.slice(0, lastSlash) : ''
  return folder ? `${folder}/styles/default.json` : 'styles/default.json'
}

export function layerFolderOf(dataKey: string): string {
  const lastSlash = dataKey.lastIndexOf('/')
  return lastSlash >= 0 ? dataKey.slice(0, lastSlash) : ''
}

export interface LayerStyle {
  id: string
  title: string
  key: string
  isDefault: boolean
}

// A layer's styles, the default first. Throws when its folder has no styled layer.
export async function listLayerStyles(connectionId: string, folder: string): Promise<LayerStyle[]> {
  const params = new URLSearchParams({ folder })
  const response = await fetch(`${API_BASE}/s3/styles/${encodeURIComponent(connectionId)}?${params}`)
  const data = await handleResponse<{ styles: LayerStyle[] }>(response)
  return data.styles
}

// Adds a style to a layer, a copy of one of its styles (its default one by default).
export async function addLayerStyle(
  connectionId: string,
  folder: string,
  title: string,
  copyFrom = 'default'
): Promise<LayerStyle> {
  const response = await fetch(`${API_BASE}/s3/styles/${encodeURIComponent(connectionId)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ folder, title, copyFrom }),
  })
  return handleResponse(response)
}

export async function uploadLayerStyle(connectionId: string, folder: string, file: File): Promise<LayerStyle> {
  const formData = new FormData()
  formData.append('folder', folder)
  formData.append('file', file)
  const response = await fetch(`${API_BASE}/s3/styles/${encodeURIComponent(connectionId)}/upload`, {
    method: 'POST',
    body: formData,
  })
  return handleResponse(response)
}

// The layer folder whose styles folder `prefix` (a browsed folder, ending in "/") is, if it is one.
export function layerFolderOfStylesPrefix(prefix: string): string | null {
  const match = /^(.+)\/styles\/$/.exec(prefix)
  return match ? match[1] : null
}

// Removes one of a layer's styles (not its default one).
export async function deleteLayerStyle(connectionId: string, folder: string, styleId: string): Promise<void> {
  const params = new URLSearchParams({ folder, id: styleId })
  const response = await fetch(`${API_BASE}/s3/styles/${encodeURIComponent(connectionId)}?${params}`, {
    method: 'DELETE',
  })
  await handleResponse<void>(response)
}

// Fetches a PMTiles layer's saved style, if one exists.
export async function getPmtilesStyle(
  connectionId: string,
  pmtilesKey: string
): Promise<Record<string, unknown> | null> {
  return getStyleFile(connectionId, styleKeyForPmtiles(pmtilesKey))
}

// Fetches a style file by its own key, if it exists.
export async function getStyleFile(
  connectionId: string,
  styleKey: string
): Promise<Record<string, unknown> | null> {
  try {
    // Same-origin proxy, not a presigned bucket URL: the saved style JSON is
    // fetched from the page, and the bucket's origin sends no CORS headers
    // (which blocked it, so the layer fell back to its default colouring).
    const response = await fetch(getS3ProxyURL(connectionId, styleKey))
    if (!response.ok) return null
    return await response.json()
  } catch {
    return null
  }
}

// Saves a style file. When it's a layer's styles/default.json the backend
// keeps the checksum in the layer's collection.json in step
// (apps.s3.portolan.record_style).
export async function saveStyleFile(
  connectionId: string,
  styleKey: string,
  style: Record<string, unknown>
): Promise<void> {
  const file = new File([JSON.stringify(style, null, 2)], styleKey.split('/').pop() ?? 'default.json', {
    type: 'application/json',
  })
  await uploadToS3(connectionId, file, styleKey)
}

export async function openStyleEditor(
  connectionId: string,
  pmtilesKey: string,
  layerName: string,
  styleKey: string = styleKeyForPmtiles(pmtilesKey)
): Promise<void> {
  const tilesUrl = await getS3PresignedUrl(connectionId, pmtilesKey)

  let sourceLayer = 'default'
  let center: [number, number] | undefined
  let zoom: number | undefined
  try {
    const pmtiles = new PMTiles(tilesUrl)
    const [metadata, header] = await Promise.all([
      pmtiles.getMetadata() as Promise<{ vector_layers?: { id: string }[] }>,
      pmtiles.getHeader(),
    ])
    sourceLayer = metadata?.vector_layers?.[0]?.id ?? 'default'
    center = [header.centerLon, header.centerLat]
    zoom = header.centerZoom
  } catch {
    // Raster PMTiles or unreadable metadata/header — Maputnik falls back to its own default view.
  }

  const existing = await getStyleFile(connectionId, styleKey)
  const style =
    existing ??
    {
      version: 8,
      name: layerName,
      sources: {
        source: { type: 'vector', url: `pmtiles://${tilesUrl}` },
      },
      layers: [
        { id: 'background', type: 'background', paint: { 'background-color': '#F5F5F2' } },
        {
          id: 'fill',
          type: 'fill',
          source: 'source',
          'source-layer': sourceLayer,
          filter: POLYGONS_ONLY,
          paint: { 'fill-color': '#54A2CC', 'fill-opacity': 0.5 },
        },
        {
          id: 'line',
          type: 'line',
          source: 'source',
          'source-layer': sourceLayer,
          paint: { 'line-color': '#54A2CC', 'line-width': 1 },
        },
        {
          id: 'circle',
          type: 'circle',
          source: 'source',
          'source-layer': sourceLayer,
          filter: POINTS_ONLY,
          paint: { 'circle-color': '#54A2CC', 'circle-radius': 4 },
        },
      ],
    }

  if (center && zoom !== undefined) {
    style.center = center
    style.zoom = zoom
  }

  // A saved style embeds a presigned pmtiles:// URL from whenever it was
  // last saved, which expires — always refresh it to the current one so a
  // previously-saved style doesn't silently fail to load its tileset.
  const sources = style.sources as Record<string, { url?: string }> | undefined
  if (sources) {
    for (const source of Object.values(sources)) {
      if (typeof source?.url === 'string' && source.url.startsWith('pmtiles://')) {
        source.url = `pmtiles://${tilesUrl}`
      }
    }
  }

  const layers = Array.isArray(style.layers) ? (style.layers as Record<string, unknown>[]) : []
  const dataLayerIndex = layers.findIndex((l) => l.type !== 'background')

  const dataUrl = `data:application/json;charset=utf-8,${encodeURIComponent(JSON.stringify(style))}`
  const params = new URLSearchParams({
    style: dataUrl,
    cbConnectionId: connectionId,
    cbStyleKey: styleKey,
  })
  if (dataLayerIndex >= 0) params.set('layer', `-~${dataLayerIndex}`)

  window.open(`/maputnik/index.html?${params.toString()}`, '_blank')
}

export async function getS3PresignedUrl(
  connectionId: string,
  key: string,
  expirationSeconds = 3600
): Promise<string> {
  const response = await fetch(
    `${API_BASE}/s3/presigned/${encodeURIComponent(connectionId)}/${encodeKey(key)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ expiration: expirationSeconds, method: 'get_object' }),
    }
  )
  const data = await handleResponse<{ url: string }>(response)
  return data.url
}
