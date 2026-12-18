import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ChakraProvider } from '@chakra-ui/react'
import type { CatalogueConnection } from '../../api/mapExplorer'

const getCatalogue = vi.fn()
const openStyleEditor = vi.fn()
const getS3PresignedUrl = vi.fn()
vi.mock('../../api/mapExplorer', () => ({
  getCatalogue: () => getCatalogue(),
  openStyleEditor: (...args: unknown[]) => openStyleEditor(...args),
  getS3PresignedUrl: (...args: unknown[]) => getS3PresignedUrl(...args),
}))
vi.mock('../../api/connection', () => ({ getConnections: async () => [] }))
vi.mock('../../api/workspace', () => ({ getWorkspaces: async () => [] }))
vi.mock('../../api/layer', () => ({ getLayers: async () => [] }))

import StacCataloguePage from './StacCataloguePage'

function layer(name: string, key: string, format: 'pmtiles' | 'cog') {
  return {
    kind: 'layer' as const,
    name,
    key,
    format,
    folder: key.slice(0, key.lastIndexOf('/')),
    thumbnailKey: null,
    size: 2048,
    updated: '2026-09-28T10:00:00Z',
  }
}

const CATALOGUE: CatalogueConnection[] = [
  {
    connectionId: 'conn',
    connectionName: 'MinIO',
    bucket: 'data',
    fromCatalog: true,
    entries: [
      layer('Roads', 'roads/roads.pmtiles', 'pmtiles'),
      {
        kind: 'group',
        id: 'conn:maps~castelo',
        name: 'Castelo Branco',
        folder: 'maps/castelo',
        sourceName: 'CasteloBranco.gpkg',
        sourceKey: 'maps/castelo/source/CasteloBranco.gpkg',
        itemCount: 2,
        thumbnailKey: null,
        updated: '2026-09-28T10:00:00Z',
        layers: [
          layer('Highway', 'maps/castelo/highway/highway.pmtiles', 'pmtiles'),
          layer('DEM', 'maps/castelo/dem/dem_3857.tif', 'cog'),
        ],
      },
    ],
  },
]

function renderPage() {
  const onOpenOnMap = vi.fn()
  render(
    <ChakraProvider>
      <StacCataloguePage onOpenOnMap={onOpenOnMap} />
    </ChakraProvider>
  )
  return onOpenOnMap
}

describe('StacCataloguePage', () => {
  beforeEach(() => {
    getCatalogue.mockReset().mockResolvedValue(CATALOGUE)
    getS3PresignedUrl.mockReset().mockResolvedValue('https://bucket.example/thumbnail.png')
    openStyleEditor.mockReset()
  })

  it('shows a GeoPackage as one card, not its layers', async () => {
    renderPage()

    expect(await screen.findByText('Castelo Branco')).toBeInTheDocument()
    expect(screen.getByText('Roads')).toBeInTheDocument()
    expect(screen.queryByText('Highway')).not.toBeInTheDocument()
    expect(screen.getByText(/2 layers · CasteloBranco\.gpkg/)).toBeInTheDocument()
    expect(screen.getByText('MinIO / data')).toBeInTheDocument()
  })

  it('opens every GeoPackage layer on the map, rasters included', async () => {
    const onOpenOnMap = renderPage()

    await userEvent.click(await screen.findByRole('button', { name: 'Open all on map' }))

    expect(onOpenOnMap).toHaveBeenCalledWith([
      expect.objectContaining({ key: 'maps/castelo/highway/highway.pmtiles', format: 'pmtiles', name: 'Highway' }),
      expect.objectContaining({ key: 'maps/castelo/dem/dem_3857.tif', format: 'cog', name: 'DEM' }),
    ])
  })

  it('browses into a GeoPackage and back with the breadcrumb', async () => {
    const onOpenOnMap = renderPage()

    await userEvent.click(await screen.findByRole('button', { name: 'Browse' }))

    expect(screen.getByText('Highway')).toBeInTheDocument()
    expect(screen.getByText('DEM')).toBeInTheDocument()
    expect(screen.queryByText('Roads')).not.toBeInTheDocument()
    // Only vector layers can have their style edited.
    expect(screen.getAllByText('Edit style')).toHaveLength(1)

    const openButtons = screen.getAllByRole('button', { name: 'Open on map' })
    await userEvent.click(openButtons[1])
    expect(onOpenOnMap).toHaveBeenCalledWith([
      expect.objectContaining({ connectionId: 'conn', bucketName: 'data', key: 'maps/castelo/dem/dem_3857.tif', format: 'cog' }),
    ])

    const breadcrumb = screen.getByRole('navigation', { name: /breadcrumb/i })
    await userEvent.click(within(breadcrumb).getByText('Catalogue'))
    expect(await screen.findByText('Roads')).toBeInTheDocument()
    expect(screen.queryByText('Highway')).not.toBeInTheDocument()
  })

  function dataset(count: number) {
    return {
      kind: 'group' as const,
      dataset: true,
      id: 'conn:waterdiepte',
      name: 'Waterdiepte',
      folder: 'waterdiepte',
      sourceName: '',
      sourceKey: null,
      itemCount: count,
      thumbnailKey: 'waterdiepte/thumbnail.png',
      updated: '2026-12-18T10:00:00Z',
      layers: Array.from({ length: count }, (_, i) =>
        layer(`Tile ${i}`, `waterdiepte/tile-${i}/tile-${i}_3857.tif`, 'cog')
      ),
    }
  }

  function withDataset(count: number) {
    getCatalogue.mockResolvedValue([{ ...CATALOGUE[0], entries: [...CATALOGUE[0].entries, dataset(count)] }])
  }

  it('shows a raster dataset as one card, with its tiles', async () => {
    withDataset(3)
    const onOpenOnMap = renderPage()

    expect(await screen.findByText('Waterdiepte')).toBeInTheDocument()
    expect(screen.getByText('Raster dataset')).toBeInTheDocument()
    expect(screen.getByText(/^3 tiles/)).toBeInTheDocument()
    expect(screen.queryByText('Tile 0')).not.toBeInTheDocument()

    await userEvent.click(screen.getAllByRole('button', { name: 'Open all on map' })[1])
    expect(onOpenOnMap).toHaveBeenCalledWith([
      expect.objectContaining({ key: 'waterdiepte/tile-0/tile-0_3857.tif', format: 'cog' }),
      expect.objectContaining({ key: 'waterdiepte/tile-1/tile-1_3857.tif' }),
      expect.objectContaining({ key: 'waterdiepte/tile-2/tile-2_3857.tif' }),
    ])
  })

  it('browses a large raster dataset a page at a time, without opening every tile at once', async () => {
    withDataset(70)
    renderPage()

    await screen.findByText('Waterdiepte')
    await userEvent.click(screen.getAllByRole('button', { name: 'Browse' })[1])

    expect(screen.getByText('Tile 0')).toBeInTheDocument()
    expect(screen.queryByText('Tile 60')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Open all on map' })).toBeDisabled()

    await userEvent.click(screen.getByRole('button', { name: 'Show more (10 left)' }))
    expect(screen.getByText('Tile 69')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Show more/ })).not.toBeInTheDocument()
  })

  it('still renders when the catalogue fails to load', async () => {
    getCatalogue.mockRejectedValue(new Error('down'))
    renderPage()
    expect(await screen.findByText(/No datasets found/)).toBeInTheDocument()
  })
})
