import React, { useEffect, useMemo, useRef, useState } from 'react'
import Canvas from './Canvas'
import ExtractedFieldsPanel from './ExtractedFieldsPanel'
import { clearSession, endConsultation, fetchControl, fetchState, ingestFrame, resumeOcr, stopOcr } from './api'
import { imageBase64ToPdfBase64 } from './pdfUtils'

const SESSION_ID = 'rxlens-session-1'

export default function App() {
  const [status, setStatus] = useState('Watching')
  const [structuredState, setStructuredState] = useState(null)
  const [error, setError] = useState(null)
  const [control, setControl] = useState({ ocr_enabled: true, processing: false })
  const [clearTick, setClearTick] = useState(0)
  const [pageId, setPageId] = useState('1')
  const [copyStatus, setCopyStatus] = useState(null)
  const [manualCopyText, setManualCopyText] = useState(null)
  const [hasLastImage, setHasLastImage] = useState(false)
  const canvasRef = useRef(null)
  const manualCopyRef = useRef(null)
  const lastImageBase64Ref = useRef(null)

  useEffect(() => {
    // HTTP mode: load the initial control + extracted state once. Frames are
    // submitted via POST /ingest-frame (see onFrame); each response carries the
    // updated fields, so no WebSocket/SSE connection is needed.
    fetchControl(SESSION_ID).then(setControl).catch(() => {})
    fetchState(SESSION_ID).then((res) => setStructuredState(res?.data ?? null)).catch(() => {})
  }, [])

  async function copyToClipboard(text) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      return false
    }
  }

  function copyViaVisibleTextarea(text) {
    setManualCopyText(text)
    return new Promise((resolve) => {
      window.requestAnimationFrame(() => {
        try {
          const ta = manualCopyRef.current
          if (!ta) {
            resolve(false)
            return
          }
          ta.focus({ preventScroll: true })
          ta.select()
          ta.setSelectionRange(0, ta.value.length)
          resolve(document.execCommand('copy'))
        } catch {
          resolve(false)
        }
      })
    })
  }

  function flashCopyStatus(message) {
    setCopyStatus(message)
    window.clearTimeout(flashCopyStatus._t)
    flashCopyStatus._t = window.setTimeout(() => setCopyStatus(null), 1600)
  }

  function setLastImageBase64(imageBase64) {
    lastImageBase64Ref.current = imageBase64
    setHasLastImage(Boolean(imageBase64))
  }

  function getCurrentImageBase64() {
    return canvasRef.current?.getSnapshot?.() || lastImageBase64Ref.current || null
  }

  function getDefaultBaseUrl() {
    try {
      const host = window.location.hostname || 'localhost'
      const proto = window.location.protocol || 'http:'
      return `${proto}//${host}:8010`
    } catch {
      return 'http://localhost:8010'
    }
  }

  function buildIngestCurl(imageBase64, { force } = { force: true }) {
    const sid = `curl-test-${new Date().toISOString().replace(/[:.]/g, '-')}`
    const ts = new Date().toISOString()
    const base = getDefaultBaseUrl()
    const endpoint = force ? '/ingest-frame?force=1' : '/ingest-frame'
    return [
      `BASE='${base}'`,
      `SID='${sid}'`,
      `TS='${ts}'`,
      `curl -sS -w "\\nHTTP %{http_code}\\n" -X POST "\${BASE}${endpoint}" \\`,
      '  -H "Content-Type: application/json" \\',
      '  --data-binary @- <<\'EOF\'',
      `{"frame":"${imageBase64}","session_id":"${sid}","timestamp":"${ts}"}`,
      'EOF',
    ].join('\n')
  }

  async function handleCopyImageBase64() {
    const b64 = getCurrentImageBase64()
    if (!b64) {
      setError('No image base64 available yet — draw something first.')
      return
    }
    const ok = await copyToClipboard(b64)
    if (!ok) {
      setError('Copy failed — your browser blocked clipboard access.')
      return
    }
    setLastImageBase64(b64)
    flashCopyStatus('Copied image base64')
  }

  async function handleCopyCurlIngest() {
    const b64 = getCurrentImageBase64()
    console.log('[Copy curl] Step 1: getCurrentImageBase64() returned', b64 ? `${b64.slice(0, 50)}... (${b64.length} chars)` : 'null')
    if (!b64) {
      setError('No image base64 available yet — draw something first.')
      return
    }
    const text = buildIngestCurl(b64, { force: false })
    console.log('[Copy curl] Step 2: buildIngestCurl() generated', text.slice(0, 200), '...')
    let ok = await copyToClipboard(text)
    console.log('[Copy curl] Step 3: copyToClipboard() returned', ok)
    if (!ok) ok = await copyViaVisibleTextarea(text)
    console.log('[Copy curl] Step 4: copyViaVisibleTextarea() returned', ok)
    if (!ok) {
      setManualCopyText(text)
      flashCopyStatus('Clipboard blocked — select curl below')
      return
    }
    setManualCopyText(text)
    setLastImageBase64(b64)
    flashCopyStatus('Curl copied')
  }

  async function handleStopAndCopyCurl() {
    setError(null)
    try {
      if (control.ocr_enabled || control.processing) {
        const result = await stopOcr(SESSION_ID)
        setControl(result.control)
        setStatus('Stopped')
      }
    } catch {
      // Even if stop fails, allow copying the curl for offline testing
    }
    await handleCopyCurlIngest()
  }

  async function handleStop() {
    const result = await stopOcr(SESSION_ID)
    setControl(result.control)
    setStatus('Stopped')
  }

  async function handleResume() {
    const result = await resumeOcr(SESSION_ID)
    setControl(result.control)
    setStatus('Watching')
    setError(null)
  }

  async function handleClear() {
    const result = await clearSession(SESSION_ID)
    setControl(result.control)
    setError(null)
    setStatus(result.control.ocr_enabled ? 'Watching' : 'Stopped')
    setClearTick((x) => x + 1)
    setStructuredState(null)
    setLastImageBase64(null)
    setCopyStatus(null)
    setManualCopyText(null)
  }

  async function handleEndConsultation() {
    const snapshot = canvasRef.current?.getSnapshot?.()
    if (!snapshot) {
      setError('No canvas content to send')
      return
    }
    setStatus('Processing')
    setError(null)
    try {
      setLastImageBase64(snapshot)
      const pdfBase64 = await imageBase64ToPdfBase64(snapshot)
      const result = await endConsultation(SESSION_ID, [
        { page_id: pageId, data_base64: pdfBase64, mime: 'application/pdf' },
      ])
      if (result?.success) {
        setStructuredState(result.data ?? null)
        setStatus('Ended')
      } else {
        setError(result?.message || 'End consultation failed')
        setStatus('Error')
      }
    } catch (err) {
      setError(err?.message || 'Backend unreachable')
      setStatus('Error')
    }
  }

  const onFrame = useMemo(() => {
    return (base64Png) => {
      setLastImageBase64(base64Png)
      // HTTP submit: POST the frame; the response carries the updated fields.
      // Returning the promise lets Canvas's in-flight guard throttle to one OCR
      // at a time (no overlapping requests).
      return ingestFrame(SESSION_ID, base64Png)
        .then((result) => {
          if (result?.success === false || result?.status === 'error') {
            setStatus('Error')
            setError(result?.message || 'OCR failed')
            return
          }
          if (result?.data) setStructuredState(result.data)
          if (result?.control) setControl(result.control)
          setStatus('Watching')
          setError(null)
        })
        .catch((err) => {
          setStatus('Error')
          setError(err?.message || 'Backend unreachable — is the server running on port 8010?')
        })
    }
  }, [])

  return (
    <>
      <header className="status-bar">
        <span className="status-label">RxLens</span>
        <span className={`status-value status-${status.toLowerCase().replace(/\s/g, '-')}`}>
          {status}
        </span>
      </header>
      {error && (
        <div className="error-banner" role="alert">
          OCR error: {error}
          <button type="button" className="error-dismiss" onClick={() => setError(null)} aria-label="Dismiss">×</button>
        </div>
      )}
      <main className="main-layout">
        <div className="left-panel">
          <h2>Draw prescription</h2>
          <div className="control-row">
            <button
              type="button"
              className="control-button control-button-warn"
              onClick={handleStop}
              disabled={!control.ocr_enabled && !control.processing}
            >
              Stop OCR
            </button>
            <button
              type="button"
              className="control-button control-button-warn"
              onClick={handleStopAndCopyCurl}
              disabled={!hasLastImage}
              title={hasLastImage ? 'Stop OCR and copy curl for /ingest-frame (new session_id)' : 'Draw first to generate an image'}
            >
              Stop + Copy curl
            </button>
            <button
              type="button"
              className="control-button"
              onClick={handleResume}
              disabled={control.ocr_enabled && !control.processing}
            >
              Resume OCR
            </button>
            <button
              type="button"
              className="control-button control-button-secondary"
              onClick={handleClear}
            >
              Clear Output
            </button>
            <button
              type="button"
              className="control-button"
              onClick={handleCopyImageBase64}
              disabled={!hasLastImage}
              title={hasLastImage ? 'Copy current canvas image base64 (PNG)' : 'Draw first to generate an image'}
            >
              Copy image base64
            </button>
            <button
              type="button"
              className="control-button"
              onClick={handleCopyCurlIngest}
              disabled={!hasLastImage}
              title={hasLastImage ? 'Copy curl for POST /ingest-frame (image base64)' : 'Draw first to generate an image'}
            >
              Copy curl
            </button>
            <button
              type="button"
              className="control-button control-button-primary"
              onClick={handleEndConsultation}
            >
              End consultation
            </button>
          </div>
          {copyStatus ? <div className="copy-status" role="status">{copyStatus}</div> : null}
          {manualCopyText ? (
            <div style={{ margin: '8px 0 14px' }}>
              <div style={{ fontSize: 13, color: '#cbd5e1', marginBottom: 6 }}>
                Copy is blocked in this browser context. Select the curl text below and copy manually.
              </div>
              <textarea
                ref={manualCopyRef}
                readOnly
                value={manualCopyText}
                onFocus={(e) => e.target.select()}
                style={{
                  width: '100%',
                  minHeight: 140,
                  fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace',
                  fontSize: 12,
                  lineHeight: 1.35,
                  padding: 10,
                  borderRadius: 8,
                  border: '1px solid #3a3f5d',
                  background: '#0b1020',
                  color: '#e8e8e8',
                  resize: 'vertical',
                }}
              />
            </div>
          ) : null}
          <Canvas
            ref={canvasRef}
            sessionId={SESSION_ID}
            ocrEnabled={control.ocr_enabled}
            clearTick={clearTick}
            onStatus={setStatus}
            onError={setError}
            onFrame={onFrame}
            onHasDrawn={(v) => setHasLastImage(Boolean(v))}
          />
        </div>
        <div className="right-panel">
          <ExtractedFieldsPanel structuredState={structuredState} />
        </div>
      </main>
    </>
  )
}
