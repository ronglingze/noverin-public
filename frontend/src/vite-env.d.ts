/// <reference types="vite/client" />
declare global { interface Window { noverin?: { openExternal(url: string): Promise<void>; notify(title: string, body: string): Promise<void>; selectWorkspaceFolder?(): Promise<string | null> } } }
export {}
