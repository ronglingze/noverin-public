import * as AlertDialogPrimitive from '@radix-ui/react-alert-dialog'
import type { ComponentProps } from 'react'

export const AlertDialog = AlertDialogPrimitive.Root
export const AlertDialogTitle = AlertDialogPrimitive.Title
export const AlertDialogDescription = AlertDialogPrimitive.Description
export const AlertDialogAction = AlertDialogPrimitive.Action
export const AlertDialogCancel = AlertDialogPrimitive.Cancel

export function AlertDialogContent({
  onBackdropClick,
  ...props
}: ComponentProps<typeof AlertDialogPrimitive.Content> & { onBackdropClick?: () => void }) {
  return <AlertDialogPrimitive.Portal>
    <AlertDialogPrimitive.Overlay className="modal-back" onMouseDown={onBackdropClick}/>
    <AlertDialogPrimitive.Content
      className="modal confirm-dialog fixed left-1/2 top-1/2 z-[51] -translate-x-1/2 -translate-y-1/2"
      {...props}
    />
  </AlertDialogPrimitive.Portal>
}
