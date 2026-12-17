import { useLayoutEffect, useRef, type ReactNode } from 'react'

export function Modal({ titleId, close, busy, children }: {
  titleId: string; close(): void; busy?: boolean; children: ReactNode
}) {
  const element = useRef<HTMLDialogElement>(null)
  useLayoutEffect(() => {
    const dialog = element.current
    dialog?.showModal()
    return () => dialog?.close()
  }, [])
  return <dialog ref={element} className="modal native-dialog" aria-labelledby={titleId}
    onCancel={event => { event.preventDefault(); if (!busy) close() }}>
    {children}
  </dialog>
}
