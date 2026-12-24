import { useRef, useState } from 'react'
import { useAuth } from '../context/AuthContext'
import GoogleSignInButton from './GoogleSignInButton'

const HEADER_BUTTON = { type: 'standard', theme: 'outline', size: 'large', text: 'signin' }

export default function AccountButton() {
  const { user, handleGoogleCredential, logout } = useAuth() ?? {}
  const dialog = useRef(null)
  const trigger = useRef(null)
  const [open, setOpen] = useState(false)

  if (user) {
    return <button type="button" className="editorial-account" onClick={logout}>Sign out</button>
  }

  return (
    <>
      <button ref={trigger} type="button" className="editorial-account" aria-haspopup="dialog" onClick={() => {
        dialog.current?.showModal()
        setOpen(true)
      }}>Sign in</button>
      <dialog ref={dialog} className="editorial-sign-in" aria-label="Sign in to ChurchMap" onClose={() => {
        setOpen(false)
        trigger.current?.focus()
      }}>
        <h2>Sign in to ChurchMap</h2>
        {open && <GoogleSignInButton options={HEADER_BUTTON} immediate onCredential={async credential => {
          await handleGoogleCredential?.(credential)
          dialog.current?.close()
        }} />}
        <button type="button" className="editorial-account" onClick={() => dialog.current?.close()}>Close</button>
      </dialog>
    </>
  )
}
