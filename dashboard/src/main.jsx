import React from 'react'
import ReactDOM from 'react-dom/client'
import { createBrowserRouter, RouterProvider } from 'react-router-dom'
import { UnsavedChangesGuard } from './components/ds/useUnsavedChanges'
import PageTitle from './components/ds/PageTitle'
import App from './App'
import './styles/globals.css'
import { installStaleBuildGuard } from './ds/staleBuild'

// A tab left open across a rebuild: reload once when a page file is gone, instead of showing an import error.
installStaleBuildGuard()
const router = createBrowserRouter([{ path: '*', element: <><UnsavedChangesGuard /><PageTitle /><App /></> }])
ReactDOM.createRoot(document.getElementById('root')).render(<RouterProvider router={router} />)
// the boot theme only covers the moment before the first draw (index.html)
requestAnimationFrame(() => requestAnimationFrame(() => document.documentElement.removeAttribute('data-cc-boot')))
