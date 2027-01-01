import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import './styles.css'
import '../../static/system-events.js'
import '../../static/tool-approval.js'

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
)
