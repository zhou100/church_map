import AccountButton from './AccountButton'

export default function EditorialHeader() {
  return (
    <nav className="editorial-nav" aria-label="Main navigation">
      <a className="editorial-wordmark" href="/">ChurchMap</a>
      <div className="editorial-nav-links">
        <a className="editorial-how" href="/#methodology">How it works</a>
        <a className="editorial-search-link" href="/search">Search churches</a>
        <AccountButton />
      </div>
    </nav>
  )
}
