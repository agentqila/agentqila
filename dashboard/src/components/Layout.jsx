import Sidebar from './Sidebar'
import Header from './Header'
import DebugBanner from './DebugBanner'
import NavFrame, { MAIN_ID } from './ds/NavFrame'

export default function Layout({ children }) {
  return (
    <div className="flex flex-col md:flex-row h-screen">
      <NavFrame><Sidebar /></NavFrame>
      <div className="flex-1 flex flex-col overflow-hidden">
        <Header />
        <DebugBanner />
        <main id={MAIN_ID} tabIndex={-1} className="flex-1 overflow-y-auto p-6 bg-cc-bg">
          {children}
        </main>
      </div>
    </div>
  )
}
