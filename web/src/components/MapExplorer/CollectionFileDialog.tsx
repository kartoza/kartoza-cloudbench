import { Modal, ModalContent, ModalOverlay } from '@chakra-ui/react'
import S3TextPreview from '../S3TextPreview'

export interface CollectionFileTarget {
  connectionId: string
  key: string
}

export default function CollectionFileDialog({
  target,
  onClose,
}: {
  target: CollectionFileTarget | null
  onClose: () => void
}) {
  return (
    <Modal isOpen={!!target} onClose={onClose} size="4xl">
      <ModalOverlay />
      <ModalContent h="80vh" overflow="hidden">
        {target && (
          <S3TextPreview
            connectionId={target.connectionId}
            objectKey={target.key}
            title={target.key}
            onClose={onClose}
          />
        )}
      </ModalContent>
    </Modal>
  )
}
