import { useEffect, useLayoutEffect, useId, useRef, useState } from 'react'
import Icon from './Icon'
import {
  EMPTY_PREFERENCES,
  KIDS_OPTIONS,
  WORSHIP_STYLES,
  hasPreferences,
  kidsNeed,
  preferencePhrase,
  preferenceSummary,
} from '../preferences'

function toggle(list, value) {
  return list.includes(value) ? list.filter(item => item !== value) : [...list, value]
}

function Chip({ active, onClick, children }) {
  return (
    <button
      type="button"
      className={`tag-filter-pill fit-chip${active ? ' tag-active' : ''}`}
      aria-pressed={active}
      onClick={onClick}
    >
      {children}
    </button>
  )
}

function ChipGroup({ question, children }) {
  const id = useId()
  return (
    <div className="fit-group" role="group" aria-labelledby={id}>
      <p className="fit-question" id={id}>{question}</p>
      <div className="fit-chips">{children}</div>
    </div>
  )
}

function Questions({ prefs, languageChips, onChange }) {
  const kids = kidsNeed(prefs.kids)
  const languageActive = language => prefs.languages.some(l => l.toLowerCase() === language.toLowerCase())
  return (
    <>
      <ChipGroup question="Services in">
        {languageChips.map(language => (
          <Chip
            key={language}
            active={languageActive(language)}
            onClick={() => onChange({
              ...prefs,
              languages: languageActive(language)
                ? prefs.languages.filter(l => l.toLowerCase() !== language.toLowerCase())
                : [...prefs.languages, language],
            })}
          >
            {language}
          </Chip>
        ))}
      </ChipGroup>
      <ChipGroup question="Sunday feels like">
        {WORSHIP_STYLES.map(style => (
          <Chip
            key={style.value}
            active={prefs.worship.includes(style.value)}
            onClick={() => onChange({ ...prefs, worship: toggle(prefs.worship, style.value) })}
          >
            {style.label}
          </Chip>
        ))}
      </ChipGroup>
      <ChipGroup question="Bringing kids">
        {KIDS_OPTIONS.map(option => (
          <Chip
            key={option.value}
            active={kids.includes(option.value)}
            onClick={() => onChange({ ...prefs, kids: kidsNeed(toggle(kids, option.value)) })}
          >
            {option.label}
          </Chip>
        ))}
      </ChipGroup>
    </>
  )
}


export default function FitPreferences({
  prefs, onChange, languageChips, className = '', openOnDesktop = false, overlay = false,
}) {
  const [openOverride, setOpen] = useState(null)
  const [desktop, setDesktop] = useState(false)
  const [announcement, setAnnouncement] = useState('')
  const open = openOverride ?? (openOnDesktop && desktop)
  const panelId = useId()
  const opener = useRef(null)
  const panel = useRef(null)
  const active = hasPreferences(prefs)

  useEffect(() => {
    if (!openOnDesktop) return undefined
    const media = window.matchMedia('(min-width: 761px)')
    const update = () => setDesktop(media.matches)
    update()
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [openOnDesktop])

  useLayoutEffect(() => {
    if (!overlay || !open) return undefined
    const button = opener.current
    const content = panel.current
    const position = () => {
      const rect = button.getBoundingClientRect()
      const width = Math.min(460, window.innerWidth - 24)
      content.style.setProperty('--fit-top', `${rect.bottom + 4}px`)
      content.style.setProperty('--fit-left', `${Math.max(12, Math.min(rect.right - width, window.innerWidth - width - 12))}px`)
    }
    const dismissOutside = event => {
      if (button.contains(event.target) || content.contains(event.target)) return
      if (content.contains(document.activeElement)) button.focus({ preventScroll: true })
      setOpen(false)
    }
    const dismissEscape = event => {
      if (event.key !== 'Escape') return
      event.preventDefault()
      setOpen(false)
      button.focus({ preventScroll: true })
    }
    position()
    window.addEventListener('resize', position)
    document.addEventListener('scroll', position, true)
    document.addEventListener('pointerdown', dismissOutside)
    document.addEventListener('keydown', dismissEscape)
    return () => {
      window.removeEventListener('resize', position)
      document.removeEventListener('scroll', position, true)
      document.removeEventListener('pointerdown', dismissOutside)
      document.removeEventListener('keydown', dismissEscape)
    }
  }, [overlay, open])

  function change(next) {
    onChange(next)
    setAnnouncement(hasPreferences(next)
      ? `Showing churches with ${preferencePhrase(next, 'and')} first.`
      : 'Preferences cleared.')
  }

  function focusFirstChip() {
    requestAnimationFrame(() => panel.current?.querySelector('.fit-chip')?.focus({ preventScroll: overlay }))
  }

  function close() {
    setOpen(false)
    opener.current?.focus({ preventScroll: overlay })
  }

  return (
    <div className={`fit-preferences ${className}${overlay ? ' fit-overlay' : ''}`}>
      <button
        type="button"
        ref={opener}
        className="fit-entry"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => {
          setOpen(!open)
          if (!open) focusFirstChip()
        }}
      >
        Make these fit you
        <span className="fit-entry-hint">{active ? preferenceSummary(prefs) : 'language, worship, kids'}</span>
        <Icon name="arrow" size={13} />
      </button>

      <div
        className="fit-panel"
        id={panelId}
        hidden={!open}
        ref={panel}
        onKeyDown={event => !overlay && event.key === 'Escape' && close()}
      >
        <p className="fit-help">Optional · Show churches that match your preferences first.</p>
        <Questions prefs={prefs} languageChips={languageChips} onChange={change} />
        <div className="fit-actions">
          <button type="button" className="fit-done" onClick={close}>Done</button>
          {active && (
            <button type="button" className="fit-clear" onClick={() => {
              change(EMPTY_PREFERENCES)
              focusFirstChip()
            }}>Clear</button>
          )}
        </div>
      </div>

      <p className="sr-only" aria-live="polite">{announcement}</p>
    </div>
  )
}
