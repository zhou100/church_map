import EditorialHeader from '../components/EditorialHeader'
import EditorialSection, { EditorialEdges } from '../components/EditorialSection'
import Seo from '../components/Seo'
import OsmDataNotice from '../components/OsmDataNotice'

export default function Privacy() {
  return (
    <>
      <EditorialHeader />
      <div className="editorial-support editorial-peach">
        <EditorialSection label="Privacy" />
        <EditorialEdges />
        <div className="content-page prose-page">
          <Seo
            title="Privacy"
            description="How ChurchMap handles location, account, and review data."
            canonicalPath="/privacy"
          />
          <h1>Privacy</h1>
          <p>ChurchMap uses only the information needed to help people find and review churches.</p>
          <h2>Location</h2>
          <p>
            If you choose “Near me,” or visit the landing page, a third-party IP location service may suggest
            a city and state. ChurchMap does not store your precise location on its servers.
          </p>
          <h2>Accounts and reviews</h2>
          <p>
            Google sign-in supplies your account identity so reviews can be attributed and protected from abuse.
            Reviews you submit are public. ChurchMap does not sell personal information.
          </p>
          <h2>After-visit check-ins</h2>
          <p>
            The after-visit check-in needs no sign-in. ChurchMap stores only your yes/no answers, the details
            they were about, the church and the time. It does not store your IP address, browser or account
            with them. To limit spam, your connection&apos;s address is held in server memory for up to an hour
            and never saved. Your browser remembers for 30 days that you checked in at that church.
          </p>
          <h2>Reports of wrong information</h2>
          <p>
            A report needs no sign-in. ChurchMap stores only the church, what you said was wrong, why, your
            optional short note and the time. It does not store your IP address, browser or account with it.
            To limit spam, your connection&apos;s address is held in server memory for up to an hour and never
            saved. Reports are read by the site owner and are not shown publicly.
          </p>
          <h2>Church information</h2>
          <p>
            Directory data comes from public records and public websites. Website-derived summaries are labeled
            so they are not mistaken for community opinion.
          </p>
          <OsmDataNotice />
          <p>
            Questions or correction requests can be filed through the project&apos;s{' '}
            <a href="https://github.com/zhou100/church_map/issues">public issue tracker</a>.
          </p>
        </div>
      </div>
    </>
  )
}
