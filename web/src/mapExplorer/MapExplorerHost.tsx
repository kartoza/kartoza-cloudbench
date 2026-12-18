import { useEffect } from 'react'
import { MapExplorer } from '@kartoza/map-explorer'
import '@kartoza/map-explorer/style.css'
import { cloudbenchDataSource } from './cloudbenchDataSource'
import { clearNodeUrlParamQuietly } from '../utils/nodeUrl'

interface MapExplorerHostProps {
  onClose: () => void
}

export default function MapExplorerHost({ onClose }: MapExplorerHostProps) {
  // A stale tree-sidebar selection (e.g. `?node=s3connection:...`) has no
  // bearing here since Map Explorer searches across every connection, so drop
  // it rather than imply a single "current" connection.
  useEffect(() => {
    clearNodeUrlParamQuietly()
  }, [])

  return (
    <MapExplorer
      dataSource={cloudbenchDataSource}
      onClose={onClose}
      emptyCatalogueMessage="No datasets found. Add an S3 or GeoServer connection first."
      noConnectionsMessage="No S3 connections configured. Add one from the main app first."
    />
  )
}
