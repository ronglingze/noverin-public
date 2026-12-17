import React from 'react'
import ReactDOM from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import App from './app/App'
import './styles/base.css'
import './styles/workstation.css'
import './styles/management.css'

const client = new QueryClient({ defaultOptions: { queries: { retry: 1, staleTime: 1500 } } })
ReactDOM.createRoot(document.getElementById('root')!).render(<React.StrictMode><QueryClientProvider client={client}><App/></QueryClientProvider></React.StrictMode>)
