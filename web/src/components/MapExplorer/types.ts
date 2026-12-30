import type { LayerFormat } from '../../api/mapExplorer'

export interface MapLayerState {
  id: string
  connectionId: string
  bucketName: string
  key: string
  name: string
  format: LayerFormat
  color: string
  opacity: number
  status: 'loading' | 'ready' | 'error'
  bounds?: [number, number, number, number]
  isVector?: boolean
  /** A COPC layer's id in the map's LidarControl. */
  pointCloudId?: string
  sourceLayer?: string
  /** The layer's saved styles (its default one first), to pick from instead of the built-in colouring. */
  savedStyles?: SavedStyleOption[]
  /** The saved style drawing the layer (an id of savedStyles); none for the built-in colouring. */
  styleId?: string
  /** Legend entries derived from the saved style drawing the layer, when there is one. */
  customLegend?: LegendItem[]
}

/** One of a layer's saved styles, as the layer's style picker offers it. */
export interface SavedStyleOption {
  id: string
  title: string
  /** The style file's own key. */
  key: string
}

export interface LegendItem {
  label: string
  color: string
  kind: 'fill' | 'line' | 'circle'
}

/** A layer discovered across any connected S3 bucket that can be searched for and added to the map. */
export interface LayerSearchOption {
  connectionId: string
  connectionName: string
  bucketName: string
  key: string
  name: string
  format: LayerFormat
}
