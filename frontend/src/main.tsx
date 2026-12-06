import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './app/App'
import { applyTheme, readTheme } from './app/theme'
import './app/design.css'
import './ui/legacy.css'

// Apply the stored theme before first paint to avoid a flash of the wrong theme.
applyTheme(readTheme())

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode><App /></React.StrictMode>,
)
