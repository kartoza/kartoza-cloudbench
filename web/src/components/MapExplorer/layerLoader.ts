/**
 * Shared PMTiles/COG/COPC layer loading logic for MapLibre maps.
 *
 * Used by both the full Map Explorer overlay (index.tsx) and the inline
 * single-layer preview shown in the main panel (S3MapPreview.tsx).
 */
import maplibregl from 'maplibre-gl'
import { PMTiles, type Protocol } from 'pmtiles'
import { getCogMetadata } from '@geomatico/maplibre-cog-protocol'
import { fromUrl } from 'geotiff'
import type { LidarControl } from 'maplibre-gl-lidar'
import { getPmtilesStyle, type LayerFormat } from '../../api/mapExplorer'
import { getS3ProxyURL } from '../../api/s3'
import { stretchRange } from '../../utils/rasterStretch'
import { withGeometryFilter } from '../../utils/geometryFilters'
import type { LegendItem } from './types'

export interface LoadedLayerInfo {
  bounds: [number, number, number, number]
  /** Vector PMTiles layers can switch between the default coloring and a saved style; raster/COG can't. */
  isVector: boolean
  sourceLayer?: string
  /** A point cloud's id in the map's LidarControl (see addCopcLayer). */
  pointCloudId?: string
}

/**
 * Streams a COPC point cloud onto the map through maplibre-gl-lidar, which
 * reads only the octree nodes in view (HTTP range requests) and draws them
 * with deck.gl. Returns its id in `lidar` and its WGS84 bounds.
 */
export async function addCopcLayer(
  lidar: LidarControl,
  url: string,
  opacity: number
): Promise<{ pointCloudId: string; bounds: [number, number, number, number] }> {
  const info = await lidar.loadPointCloud(url)
  lidar.setOpacity(opacity / 100)
  const { minX, minY, maxX, maxY } = info.bounds
  return { pointCloudId: info.id, bounds: [minX, minY, maxX, maxY] }
}

/** How a COG's saved default style (styles/default.json) says to draw it. */
export interface CogStyle {
  /** The source URL's "#color:..." (or "#dem") part, which the cog:// protocol reads; includes the "#". */
  hash: string
  /** The raster layer's raster-* paint properties, bar raster-opacity (the layer's opacity slider owns that). */
  paint: Record<string, unknown>
}

/** Picks what the map can use out of a COG's saved style; nothing if it has none. */
export function cogStyleFrom(style: Record<string, unknown> | null): CogStyle {
  const sources = Object.values((style?.sources ?? {}) as Record<string, { type?: string; url?: unknown }>)
  const sourceUrl = sources.find((source) => source?.type === 'raster' && typeof source.url === 'string')?.url
  const hashAt = typeof sourceUrl === 'string' ? sourceUrl.indexOf('#') : -1
  const layers = Array.isArray(style?.layers) ? (style.layers as { type?: string; paint?: Record<string, unknown> }[]) : []
  const paint = layers.find((layer) => layer.type === 'raster')?.paint ?? {}
  return {
    hash: hashAt >= 0 ? (sourceUrl as string).slice(hashAt) : '',
    paint: Object.fromEntries(
      Object.entries(paint).filter(([name]) => name.startsWith('raster-') && name !== 'raster-opacity')
    ),
  }
}

/**
 * A colour ramp for a COG whose style has none, when the protocol's default
 * ("photo") rendering can't draw it: one band of more than 8 bits, such as a
 * Float32 DEM. That rendering divides by 2^bits (all black) and, without a
 * NoData value, paints the tiles' area outside the raster opaque white. A
 * `#color:` ramp fixes both: the colour renderer leaves NoData, NaN and the
 * out-of-raster fill transparent. Black is low, as in the original-CRS GeoTIFF
 * preview. The range is the 2–98% stretch (utils/rasterStretch) of the
 * smallest overview.
 * Returns '' when the default rendering is fine or the range can't be read.
 */
export async function defaultCogHash(url: string): Promise<string> {
  const tiff = await fromUrl(url)
  const first = await tiff.getImage(0)
  const sampleFormat = first.getSampleFormat(0) ?? 1
  if (first.getSamplesPerPixel() !== 1) return ''
  if (first.getBitsPerSample(0) <= 8 && sampleFormat === 1) return ''

  let smallest = first
  const count = await tiff.getImageCount()
  for (let i = 1; i < count; i++) {
    const image = await tiff.getImage(i)
    const isMask = (((await image.fileDirectory.loadValue('NewSubfileType')) as number | undefined) ?? 0) & 4
    if (!isMask && image.getWidth() < smallest.getWidth()) smallest = image
  }

  const [band] = (await smallest.readRasters({ samples: [0] })) as unknown as ArrayLike<number>[]
  const range = stretchRange(band, first.getGDALNoData())
  if (!range) return ''
  return `#color:BrewerGreys9,${range.min},${range.max},-c`
}

export async function addCogLayer(
  mapInstance: maplibregl.Map,
  layerId: string,
  url: string,
  opacity: number,
  style: CogStyle = { hash: '', paint: {} }
): Promise<[number, number, number, number]> {
  const metadata = await getCogMetadata(url)
  if (!metadata.bbox) throw new Error('COG has no readable bounding box.')

  mapInstance.addSource(layerId, {
    type: 'raster',
    url: `cog://${url}${style.hash}`,
    tileSize: 256,
  })
  mapInstance.addLayer({
    id: layerId,
    type: 'raster',
    source: layerId,
    paint: { ...style.paint, 'raster-opacity': opacity / 100 },
  })

  return metadata.bbox
}

/**
 * Draws an already-added COG layer with another of its styles: its source
 * again, with the style's colour ramp, and its layer with the style's paint -
 * where it was in the map's layer order.
 */
export function applyCogStyle(
  mapInstance: maplibregl.Map,
  layerId: string,
  url: string,
  opacity: number,
  style: CogStyle
): void {
  const order = (mapInstance.getStyle()?.layers ?? []).map((l) => l.id)
  const at = order.indexOf(layerId)
  const beforeId = at >= 0 ? order.slice(at + 1).find((id) => !!mapInstance.getLayer(id)) : undefined
  if (mapInstance.getLayer(layerId)) mapInstance.removeLayer(layerId)
  if (mapInstance.getSource(layerId)) mapInstance.removeSource(layerId)
  mapInstance.addSource(layerId, { type: 'raster', url: `cog://${url}${style.hash}`, tileSize: 256 })
  mapInstance.addLayer(
    {
      id: layerId,
      type: 'raster',
      source: layerId,
      paint: { ...style.paint, 'raster-opacity': opacity / 100 },
    } as maplibregl.LayerSpecification,
    beforeId
  )
}

export function isRenderedIdFor(renderedId: string, layerId: string): boolean {
  return (
    renderedId === `${layerId}-fill` ||
    renderedId === `${layerId}-line` ||
    renderedId === `${layerId}-circle` ||
    renderedId.startsWith(`${layerId}-custom-`)
  )
}

/** Removes any rendered layer(s) previously added for this id (default fill/line/circle, or a custom style's layers). */
export function removeRenderedLayers(mapInstance: maplibregl.Map, layerId: string): void {
  const ids = (mapInstance.getStyle()?.layers ?? [])
    .map((l) => l.id)
    .filter((id) => id === layerId || id.startsWith(`${layerId}-`))
  for (const id of ids) {
    if (mapInstance.getLayer(id)) mapInstance.removeLayer(id)
  }
}

/** Renders a vector PMTiles source either with the default fill/line/circle paint, or a saved custom style's own layers. */
export function applyPmtilesVectorStyle(
  mapInstance: maplibregl.Map,
  layerId: string,
  sourceLayerName: string,
  color: string,
  opacity: number,
  customStyle: Record<string, unknown> | null
): void {
  removeRenderedLayers(mapInstance, layerId)

  const customLayers = Array.isArray(customStyle?.layers) ? (customStyle.layers as Record<string, unknown>[]) : null
  if (customLayers) {
    customLayers
      .filter((layerDef) => layerDef.type !== 'background')
      .forEach((layerDef, i) => {
        mapInstance.addLayer({
          ...withGeometryFilter(layerDef),
          id: `${layerId}-custom-${i}`,
          source: layerId,
          'source-layer': (layerDef['source-layer'] as string | undefined) || sourceLayerName,
        } as maplibregl.LayerSpecification)
      })
    return
  }

  const defaults: Record<string, unknown>[] = [
    { id: `${layerId}-fill`, type: 'fill', paint: { 'fill-color': color, 'fill-opacity': opacity / 100 } },
    // Lines, and the polygons' outlines.
    { id: `${layerId}-line`, type: 'line', paint: { 'line-color': color, 'line-width': 1 } },
    {
      id: `${layerId}-circle`,
      type: 'circle',
      paint: {
        'circle-color': color,
        'circle-opacity': opacity / 100,
        'circle-radius': 4,
        'circle-stroke-color': '#ffffff',
        'circle-stroke-width': 1,
      },
    },
  ]
  defaults.forEach((layerDef) => {
    mapInstance.addLayer({
      ...withGeometryFilter(layerDef),
      source: layerId,
      'source-layer': sourceLayerName,
    } as maplibregl.LayerSpecification)
  })
}

const COLOR_PAINT_PROPS: Record<string, [string, LegendItem['kind']]> = {
  fill: ['fill-color', 'fill'],
  'fill-extrusion': ['fill-extrusion-color', 'fill'],
  line: ['line-color', 'line'],
  circle: ['circle-color', 'circle'],
}

function formatLegendValue(value: unknown): string {
  return Array.isArray(value) ? value.map(String).join(', ') : String(value)
}

/**
 * Best-effort legend entries for a saved MapLibre style: a plain color gives
 * one entry per style layer, and `match`/`step`/`interpolate` color
 * expressions are expanded into one entry per class/stop.
 */
export function legendItemsFromStyle(style: Record<string, unknown>): LegendItem[] {
  const styleLayers = Array.isArray(style.layers) ? (style.layers as Record<string, unknown>[]) : []
  const items: LegendItem[] = []
  const seen = new Set<string>()
  const push = (label: string, color: unknown, kind: LegendItem['kind']) => {
    if (typeof color !== 'string') return
    const dedupeKey = `${kind}|${label}|${color}`
    if (seen.has(dedupeKey)) return
    seen.add(dedupeKey)
    items.push({ label, color, kind })
  }

  for (const layerDef of styleLayers) {
    const colorProp = COLOR_PAINT_PROPS[layerDef.type as string]
    if (!colorProp) continue
    const [prop, kind] = colorProp
    const value = (layerDef.paint as Record<string, unknown> | undefined)?.[prop]
    const baseLabel = (layerDef.id as string | undefined) ?? String(layerDef.type)

    if (!Array.isArray(value)) {
      push(baseLabel, value, kind)
      continue
    }

    const [op, ...args] = value
    if (op === 'match') {
      // ['match', input, label1, color1, label2, color2, ..., fallback]
      const cases = args.slice(1)
      for (let i = 0; i + 1 < cases.length; i += 2) push(formatLegendValue(cases[i]), cases[i + 1], kind)
      if (cases.length % 2 === 1) push('Other', cases[cases.length - 1], kind)
    } else if (op === 'step') {
      // ['step', input, baseColor, stop1, color1, stop2, color2, ...]
      const stops = args.slice(2)
      push(stops.length > 0 ? `< ${formatLegendValue(stops[0])}` : baseLabel, args[1], kind)
      for (let i = 0; i + 1 < stops.length; i += 2) push(`≥ ${formatLegendValue(stops[i])}`, stops[i + 1], kind)
    } else if (op === 'interpolate' || op === 'interpolate-hcl' || op === 'interpolate-lab') {
      // ['interpolate', interpolation, input, stop1, color1, stop2, color2, ...]
      const stops = args.slice(2)
      for (let i = 0; i + 1 < stops.length; i += 2) push(formatLegendValue(stops[i]), stops[i + 1], kind)
    } else if (op === 'case') {
      // ['case', cond1, color1, cond2, color2, ..., fallback] — conditions aren't human-readable.
      for (let i = 0; i + 1 < args.length; i += 2) push(`${baseLabel} ${i / 2 + 1}`, args[i + 1], kind)
      if (args.length % 2 === 1) push('Other', args[args.length - 1], kind)
    }
  }

  return items
}

/** Fetches and renders a single layer's source/layer(s) onto the map. */
export async function loadLayerOntoMap(
  mapInstance: maplibregl.Map,
  protocol: Protocol,
  connectionId: string,
  layer: { id: string; key: string; format: LayerFormat; color: string; opacity: number },
  // The map's point cloud control, created on first use (COPC only).
  getLidar?: () => LidarControl
): Promise<LoadedLayerInfo> {
  // Everything streams through the same-origin proxy, never a presigned
  // bucket URL (the bucket sends no CORS headers, so a page fetch of one
  // fails "Request failed"). COG and PMTiles are fetched on the main thread,
  // where the patched window.fetch (api/common.ts) adds the auth token. COPC
  // is read in a Web Worker (maplibre-gl-lidar), which that patch can't reach
  // and which can't set an Authorization header, so its proxy URL carries the
  // token as a ?token= query parameter instead (QueryTokenAuthentication on
  // the proxy view) — no bucket CORS needed.
  if (layer.format === 'copc') {
    if (!getLidar) throw new Error('This map cannot show point clouds.')
    // The COPC reader parses the URL with `new URL(source)` (no base) and
    // fetches it from its Worker, so it must be absolute, not the root-relative
    // `/api/...` the proxy helper returns. Resolve it against this page's origin
    // (same-origin, so no bucket CORS) and add the token the Worker can't send
    // as a header.
    const token = localStorage.getItem('token')
    const url = new URL(getS3ProxyURL(connectionId, layer.key), window.location.origin)
    if (token) url.searchParams.set('token', token)
    const { pointCloudId, bounds } = await addCopcLayer(getLidar(), url.toString(), layer.opacity)
    return { bounds, isVector: false, pointCloudId }
  }

  const url = getS3ProxyURL(connectionId, layer.key)

  if (layer.format === 'cog') {
    // Drawn the way the layer's saved default style says (colour ramp, paint).
    const style = cogStyleFrom(await getPmtilesStyle(connectionId, layer.key))
    if (!style.hash) style.hash = await defaultCogHash(url).catch(() => '')
    const bounds = await addCogLayer(mapInstance, layer.id, url, layer.opacity, style)
    return { bounds, isVector: false }
  }

  const pmtiles = new PMTiles(url)
  protocol.add(pmtiles)
  const header = await pmtiles.getHeader()
  const sourceUrl = `pmtiles://${url}`
  const isRaster = header.tileType >= 2
  const bounds: [number, number, number, number] = [header.minLon, header.minLat, header.maxLon, header.maxLat]

  if (isRaster) {
    mapInstance.addSource(layer.id, { type: 'raster', url: sourceUrl, tileSize: 256 })
    mapInstance.addLayer({
      id: layer.id,
      type: 'raster',
      source: layer.id,
      paint: { 'raster-opacity': layer.opacity / 100 },
    })
    return { bounds, isVector: false }
  }

  const metadata = (await pmtiles.getMetadata()) as { vector_layers?: { id: string }[] }
  const sourceLayerName = metadata?.vector_layers?.[0]?.id ?? 'default'
  mapInstance.addSource(layer.id, { type: 'vector', url: sourceUrl })
  applyPmtilesVectorStyle(mapInstance, layer.id, sourceLayerName, layer.color, layer.opacity, null)

  return { bounds, isVector: true, sourceLayer: sourceLayerName }
}

export function layerNameFromKey(key: string, format: LayerFormat): string {
  const base = key.split('/').pop() ?? key
  if (format === 'copc') return base.replace(/\.copc\.laz$/i, '')
  return format === 'cog' ? base.replace(/\.tiff?$/i, '') : base.replace(/\.pmtiles$/i, '')
}

/** Stable, content-derived id so the same object is never added twice and needs no counter. */
export function layerIdFor(option: { connectionId: string; bucketName: string; key: string; format: LayerFormat }): string {
  const slug = `${option.connectionId}-${option.bucketName}-${option.key}`.replace(/[^a-zA-Z0-9]/g, '_')
  return `${option.format}-${slug}`
}
