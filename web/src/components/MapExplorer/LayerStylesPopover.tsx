import { useState } from 'react'
import {
  Badge,
  Box,
  Button,
  HStack,
  IconButton,
  Input,
  Link as ChakraLink,
  Popover,
  PopoverArrow,
  PopoverBody,
  PopoverCloseButton,
  PopoverContent,
  PopoverHeader,
  PopoverTrigger,
  Select,
  Spinner,
  Text,
  Tooltip,
  VStack,
} from '@chakra-ui/react'
import { FiPlus, FiTrash2 } from 'react-icons/fi'
import {
  addLayerStyle,
  deleteLayerStyle,
  layerFolderOf,
  listLayerStyles,
  openStyleEditor,
  type LayerFormat,
  type LayerStyle,
} from '../../api/mapExplorer'
import StyleJsonDialog, { type StyleJsonTarget } from '../dialogs/StyleJsonDialog'

interface LayerStylesPopoverProps {
  connectionId: string
  // The layer's file the map draws (PMTiles, or a Web Mercator COG).
  dataKey: string
  name: string
  format: LayerFormat
}

// A layer's styles - its default one and any added to it - each opened to
// edit (a vector layer's in Maputnik, a raster's as JSON: Maputnik can't
// draw a COG); a new one starts as a copy of one of them.
export default function LayerStylesPopover({ connectionId, dataKey, name, format }: LayerStylesPopoverProps) {
  const folder = layerFolderOf(dataKey)
  const [styles, setStyles] = useState<LayerStyle[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [newTitle, setNewTitle] = useState('')
  const [copyFrom, setCopyFrom] = useState('default')
  const [isAdding, setIsAdding] = useState(false)
  // The style whose remove button was clicked once: a second click removes it.
  const [confirmingRemove, setConfirmingRemove] = useState<string | null>(null)
  const [editingJson, setEditingJson] = useState<StyleJsonTarget | null>(null)

  async function load() {
    setError(null)
    setConfirmingRemove(null)
    try {
      setStyles(await listLayerStyles(connectionId, folder))
    } catch (loadError) {
      setStyles([])
      setError((loadError as Error).message)
    }
  }

  function edit(style: LayerStyle) {
    const title = style.isDefault ? name : `${name} - ${style.title}`
    if (format === 'cog') setEditingJson({ connectionId, styleKey: style.key, name: title })
    else openStyleEditor(connectionId, dataKey, title, style.key)
  }

  async function add() {
    const title = newTitle.trim()
    if (!title) return
    setIsAdding(true)
    setError(null)
    try {
      const style = await addLayerStyle(connectionId, folder, title, copyFrom)
      setStyles((current) => [...(current ?? []), style])
      setNewTitle('')
      edit(style)
    } catch (addError) {
      setError((addError as Error).message)
    } finally {
      setIsAdding(false)
    }
  }

  async function remove(style: LayerStyle) {
    if (confirmingRemove !== style.id) {
      setConfirmingRemove(style.id)
      return
    }
    setConfirmingRemove(null)
    setError(null)
    try {
      await deleteLayerStyle(connectionId, folder, style.id)
      setStyles((current) => (current ?? []).filter((s) => s.id !== style.id))
      if (copyFrom === style.id) setCopyFrom('default')
    } catch (removeError) {
      setError((removeError as Error).message)
    }
  }

  return (
    <>
      <Popover placement="top-end" isLazy onOpen={load}>
        <PopoverTrigger>
          <ChakraLink as="button" fontSize="sm" color="gray.500">
            Styles
          </ChakraLink>
        </PopoverTrigger>
        <PopoverContent w="300px">
          <PopoverArrow />
          <PopoverCloseButton />
          <PopoverHeader fontSize="sm" fontWeight="semibold">
            Styles of {name}
          </PopoverHeader>
          <PopoverBody>
            {styles === null ? (
              <Spinner size="sm" />
            ) : (
              <VStack align="stretch" spacing={1}>
                {styles.map((style) => (
                  <HStack key={style.id} justify="space-between">
                    <Tooltip label={format === 'cog' ? 'Edit as JSON' : 'Edit in Maputnik'} fontSize="xs">
                      <ChakraLink as="button" fontSize="sm" textAlign="left" noOfLines={1} onClick={() => edit(style)}>
                        {style.title}
                      </ChakraLink>
                    </Tooltip>
                    {style.isDefault ? (
                      <Badge fontSize="2xs">Default</Badge>
                    ) : confirmingRemove === style.id ? (
                      <Button size="xs" colorScheme="red" variant="ghost" onClick={() => remove(style)}>
                        Remove?
                      </Button>
                    ) : (
                      <IconButton
                        aria-label={`Remove style ${style.title}`}
                        icon={<FiTrash2 size={12} />}
                        size="xs"
                        variant="ghost"
                        onClick={() => remove(style)}
                      />
                    )}
                  </HStack>
                ))}
                {styles.length > 0 && (
                  <Box borderTopWidth="1px" pt={2} mt={1}>
                    <Text fontSize="xs" color="gray.500" mb={1}>
                      New style
                    </Text>
                    <VStack align="stretch" spacing={2}>
                      <Input
                        size="sm"
                        placeholder="Name, e.g. Night"
                        value={newTitle}
                        onChange={(event) => setNewTitle(event.target.value)}
                        onKeyDown={(event) => {
                          if (event.key === 'Enter') add()
                        }}
                      />
                      {styles.length > 1 && (
                        <Select
                          size="sm"
                          aria-label="Copy of"
                          value={copyFrom}
                          onChange={(event) => setCopyFrom(event.target.value)}
                        >
                          {styles.map((style) => (
                            <option key={style.id} value={style.id}>
                              Copy of {style.title}
                            </option>
                          ))}
                        </Select>
                      )}
                      <Button
                        size="sm"
                        leftIcon={<FiPlus />}
                        colorScheme="accent"
                        onClick={add}
                        isLoading={isAdding}
                        isDisabled={!newTitle.trim()}
                      >
                        Add and edit
                      </Button>
                    </VStack>
                  </Box>
                )}
                {error && (
                  <Text fontSize="xs" color="red.500">
                    {error}
                  </Text>
                )}
              </VStack>
            )}
          </PopoverBody>
        </PopoverContent>
      </Popover>
      <StyleJsonDialog target={editingJson} onClose={() => setEditingJson(null)} />
    </>
  )
}
