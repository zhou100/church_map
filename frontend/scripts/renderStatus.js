import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'

export function renderStatus(Status, initialStats = null) {
  return renderToStaticMarkup(React.createElement(Status, { initialStats }))
}
