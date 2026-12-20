import { useEffect } from 'react'
import { useLocation } from 'react-router-dom'
import { pageTitle } from '../../ds/pageTitle'

/** Sets document.title from the page you are on (both shells): mounted once, next to the router's guard. Renders nothing. */
export default function PageTitle() {
  const { pathname } = useLocation()
  useEffect(() => { document.title = pageTitle(pathname) }, [pathname])
  return null
}
