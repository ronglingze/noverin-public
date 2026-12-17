import { create } from 'zustand'
import { persist } from 'zustand/middleware'

export type Theme = 'system' | 'light' | 'dark'

export const useWorkbench = create<{
  sidebar: boolean
  inspector: boolean
  theme: Theme
  setSidebar(value: boolean): void
  setInspector(value: boolean): void
  setTheme(value: Theme): void
}>()(persist(set => ({
  sidebar: window.innerWidth > 820,
  inspector: false,
  theme: 'system',
  setSidebar: sidebar => set({ sidebar }),
  setInspector: inspector => set({ inspector }),
  setTheme: theme => set({ theme }),
}), { name: 'noverin:layout' }))
