import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mapExplorerApi = vi.hoisted(() => ({
  getCatalogue: vi.fn(),
  getLayerCollection: vi.fn(),
  getLayerCollections: vi.fn(),
  getS3PresignedUrl: vi.fn(),
  getStyleFile: vi.fn(),
  listAllLayerObjects: vi.fn(),
  openStyleEditor: vi.fn(),
}))
const getConnections = vi.hoisted(() => vi.fn())
const getWorkspaces = vi.hoisted(() => vi.fn())
const getLayers = vi.hoisted(() => vi.fn())

vi.mock('../api/mapExplorer', () => mapExplorerApi)
vi.mock('../api/connection', () => ({ getConnections }))
vi.mock('../api/workspace', () => ({ getWorkspaces }))
vi.mock('../api/layer', () => ({ getLayers }))
vi.mock('../api/s3', () => ({
  getS3ProxyURL: (connectionId: string, key: string) => `/api/s3/proxy/${connectionId}/${key}`,
}))

import { cloudbenchDataSource as ds } from './cloudbenchDataSource'

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
})

afterEach(() => {
  localStorage.clear()
})

describe('cloudbenchDataSource', () => {
  it('delegates catalogue, layer and collection reads to the API helpers', async () => {
    mapExplorerApi.listAllLayerObjects.mockResolvedValue({ hasConnections: true, entries: [] })
    mapExplorerApi.getCatalogue.mockResolvedValue([])
    mapExplorerApi.getLayerCollections.mockResolvedValue([{ id: 'a' }])
    mapExplorerApi.getLayerCollection.mockResolvedValue({ id: 'a' })

    await expect(ds.listLayers()).resolves.toEqual({ hasConnections: true, entries: [] })
    await expect(ds.getCatalogue()).resolves.toEqual([])
    await expect(ds.listCollections()).resolves.toEqual([{ id: 'a' }])
    await expect(ds.getCollection('a')).resolves.toEqual({ id: 'a' })
    expect(mapExplorerApi.getLayerCollection).toHaveBeenCalledWith('a')
  })

  it('serves layers through the same-origin proxy', () => {
    expect(ds.layerUrl('c1', 'a/b.pmtiles')).toBe('/api/s3/proxy/c1/a/b.pmtiles')
  })

  it('gives a Worker an absolute COPC URL carrying the token', () => {
    localStorage.setItem('token', 'abc123')
    const url = new URL(ds.layerUrl('c1', 'cloud.copc.laz', { worker: true }))
    expect(url.origin).toBe(window.location.origin)
    expect(url.pathname).toBe('/api/s3/proxy/c1/cloud.copc.laz')
    expect(url.searchParams.get('token')).toBe('abc123')
  })

  it('leaves the token off a Worker URL when signed out', () => {
    const url = new URL(ds.layerUrl('c1', 'cloud.copc.laz', { worker: true }))
    expect(url.searchParams.has('token')).toBe(false)
  })

  it('uses presigned URLs for thumbnails and downloads', async () => {
    mapExplorerApi.getS3PresignedUrl.mockResolvedValue('https://bucket/signed')

    await expect(ds.thumbnailUrl('c1', 'a/thumbnail.png')).resolves.toBe('https://bucket/signed')
    await expect(ds.downloadUrl?.('c1', 'a/b.pmtiles')).resolves.toBe('https://bucket/signed')
    expect(mapExplorerApi.getS3PresignedUrl).toHaveBeenCalledWith('c1', 'a/thumbnail.png')
    expect(mapExplorerApi.getS3PresignedUrl).toHaveBeenCalledWith('c1', 'a/b.pmtiles')
  })

  it('reads saved styles and opens the Maputnik editor through the API helpers', async () => {
    mapExplorerApi.getStyleFile.mockResolvedValue({ version: 8 })
    mapExplorerApi.openStyleEditor.mockResolvedValue(undefined)

    await expect(ds.getStyle('c1', 'a/styles/default.json')).resolves.toEqual({ version: 8 })
    await ds.editStyle?.('c1', 'a/b.pmtiles', 'Roads')
    expect(mapExplorerApi.getStyleFile).toHaveBeenCalledWith('c1', 'a/styles/default.json')
    expect(mapExplorerApi.openStyleEditor).toHaveBeenCalledWith('c1', 'a/b.pmtiles', 'Roads')
  })

  describe('getExtraCatalogueSections', () => {
    it('builds one section per workspace with layers, with a WMS preview link', async () => {
      getConnections.mockResolvedValue([{ id: 'g1', name: 'GS', url: 'https://gs.example/geoserver/' }])
      getWorkspaces.mockResolvedValue([{ name: 'topp' }, { name: 'empty' }])
      getLayers.mockImplementation(async (_conn: string, workspace: string) =>
        workspace === 'topp' ? [{ name: 'roads', storeType: 'dataStore' }, { name: 'plain' }] : [],
      )

      const sections = (await ds.getExtraCatalogueSections?.()) ?? []

      expect(sections).toHaveLength(1)
      expect(sections[0].id).toBe('gs-g1-topp')
      expect(sections[0].title).toBe('GS / topp')
      expect(sections[0].items.map((i) => i.description)).toEqual(['GeoServer dataStore', 'GeoServer layer'])
      const href = new URL(sections[0].items[0].downloadHref as string)
      expect(href.origin + href.pathname).toBe('https://gs.example/geoserver/wms')
      expect(href.searchParams.get('layers')).toBe('topp:roads')
      expect(href.searchParams.get('request')).toBe('GetMap')
    })

    it('skips a workspace that fails to list and carries on', async () => {
      getConnections.mockResolvedValue([{ id: 'g1', name: 'GS', url: 'https://gs.example' }])
      getWorkspaces.mockResolvedValue([{ name: 'bad' }, { name: 'good' }])
      getLayers.mockImplementation(async (_conn: string, workspace: string) => {
        if (workspace === 'bad') throw new Error('boom')
        return [{ name: 'l1' }]
      })

      const sections = (await ds.getExtraCatalogueSections?.()) ?? []

      expect(sections.map((s) => s.id)).toEqual(['gs-g1-good'])
    })

    it('is empty when connections cannot be listed', async () => {
      getConnections.mockRejectedValue(new Error('down'))

      await expect(ds.getExtraCatalogueSections?.()).resolves.toEqual([])
    })
  })
})
