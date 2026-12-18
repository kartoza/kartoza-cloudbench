import type { CatalogueSection, DataSource } from '@kartoza/map-explorer'
import {
  getCatalogue,
  getLayerCollection,
  getLayerCollections,
  getS3PresignedUrl,
  getStyleFile,
  listAllLayerObjects,
  openStyleEditor,
} from '../api/mapExplorer'
import { getS3ProxyURL } from '../api/s3'
import { getConnections } from '../api/connection'
import { getWorkspaces } from '../api/workspace'
import { getLayers } from '../api/layer'

function wmsPreviewUrl(baseUrl: string, workspace: string, layerName: string): string {
  const params = new URLSearchParams({
    service: 'WMS',
    version: '1.1.0',
    request: 'GetMap',
    layers: `${workspace}:${layerName}`,
    bbox: '-180,-90,180,90',
    width: '1024',
    height: '512',
    srs: 'EPSG:4326',
    format: 'image/png',
  })
  return `${baseUrl.replace(/\/$/, '')}/wms?${params}`
}

export async function buildGeoServerSections(): Promise<CatalogueSection[]> {
  const connections = await getConnections().catch(() => [])
  const sections: CatalogueSection[] = []

  for (const connection of connections) {
    const workspaces = await getWorkspaces(connection.id).catch(() => [])
    for (const workspace of workspaces) {
      try {
        const layers = await getLayers(connection.id, workspace.name)
        if (layers.length === 0) continue
        sections.push({
          id: `gs-${connection.id}-${workspace.name}`,
          title: `${connection.name} / ${workspace.name}`,
          items: layers.map((layer) => ({
            id: `gs-${connection.id}-${workspace.name}-${layer.name}`,
            title: layer.name,
            description: layer.storeType ? `GeoServer ${layer.storeType}` : 'GeoServer layer',
            downloadHref: wmsPreviewUrl(connection.url, workspace.name, layer.name),
          })),
        })
      } catch {
        // A workspace failing to list shouldn't block the rest of the catalogue.
      }
    }
  }

  return sections
}

// Everything streams through the same-origin proxy, never a presigned bucket
// URL (the bucket sends no CORS headers). Main-thread fetches get the auth
// token from the patched window.fetch (api/common.ts). COPC is read in a Web
// Worker (maplibre-gl-lidar), which that patch can't reach and which can't set
// an Authorization header, so its proxy URL carries the token as a ?token=
// query parameter instead (QueryTokenAuthentication on the proxy view).
function layerUrl(connectionId: string, key: string, options?: { worker?: boolean }): string {
  const proxyUrl = getS3ProxyURL(connectionId, key)
  if (!options?.worker) return proxyUrl
  // The COPC reader parses the URL with `new URL(source)` (no base), so it must
  // be absolute, not the root-relative `/api/...` the proxy helper returns.
  const url = new URL(proxyUrl, window.location.origin)
  const token = localStorage.getItem('token')
  if (token) url.searchParams.set('token', token)
  return url.toString()
}

export const cloudbenchDataSource: DataSource = {
  listLayers: () => listAllLayerObjects(),
  getCatalogue: () => getCatalogue(),
  listCollections: () => getLayerCollections(),
  getCollection: (id) => getLayerCollection(id),
  layerUrl,
  // Presigned rather than proxied: an <img> can't send the API token header.
  thumbnailUrl: (connectionId, key) => getS3PresignedUrl(connectionId, key),
  getStyle: (connectionId, styleKey) => getStyleFile(connectionId, styleKey),
  editStyle: (connectionId, pmtilesKey, layerName) => openStyleEditor(connectionId, pmtilesKey, layerName),
  downloadUrl: (connectionId, key) => getS3PresignedUrl(connectionId, key),
  getExtraCatalogueSections: () => buildGeoServerSections(),
}
