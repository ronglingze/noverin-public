import { createContext, useCallback, useContext, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogTitle } from './alert-dialog'

type Confirmation = { title: string; message: string; confirmLabel: string; destructive?: boolean }
type Pending = Confirmation & { resolve: (accepted: boolean) => void; previousFocus: HTMLElement | null }

const ConfirmContext = createContext<((confirmation: Confirmation) => Promise<boolean>) | null>(null)

export function useConfirmAction() {
  const confirm = useContext(ConfirmContext)
  if (!confirm) throw new Error('ConfirmProvider is missing')
  return confirm
}

export function ConfirmProvider({ children }: { children: ReactNode }) {
  // 全局确认框把用户选择包装成 Promise，并在关闭后恢复先前焦点。
  const [pending, setPending] = useState<Pending | null>(null)
  const pendingRef = useRef<Pending | null>(null)

  const settle = useCallback((accepted: boolean) => {
    const current = pendingRef.current
    if (!current) return
    pendingRef.current = null
    setPending(null)
    current.resolve(accepted)
    window.setTimeout(() => current.previousFocus?.focus(), 0)
  }, [])

  const confirm = useCallback((request: Confirmation) => new Promise<boolean>(resolve => {
    if (pendingRef.current) {
      resolve(false)
      return
    }
    const next = { ...request, resolve, previousFocus: document.activeElement as HTMLElement | null }
    pendingRef.current = next
    setPending(next)
  }), [])

  return <ConfirmContext.Provider value={confirm}>
    {children}
    <AlertDialog open={pending !== null} onOpenChange={open => { if (!open) settle(false) }}>
      {pending && <AlertDialogContent onCloseAutoFocus={event => event.preventDefault()} onBackdropClick={() => settle(false)}>
        <AlertDialogTitle>{pending.title}</AlertDialogTitle>
        <AlertDialogDescription>{pending.message}</AlertDialogDescription>
        <div className="modal-actions">
          <AlertDialogCancel>返回</AlertDialogCancel>
          <AlertDialogAction className={pending.destructive ? 'confirm-danger' : 'primary'} onClick={() => settle(true)}>
            {pending.confirmLabel}
          </AlertDialogAction>
        </div>
      </AlertDialogContent>}
    </AlertDialog>
  </ConfirmContext.Provider>
}
