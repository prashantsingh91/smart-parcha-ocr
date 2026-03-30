import React, { useEffect, useMemo, useRef, useState } from 'react'
import Canvas from './Canvas'
import ExtractedFieldsPanel from './ExtractedFieldsPanel'
import { clearSession, connectLiveWs, endConsultation, fetchControl, resumeOcr, stopOcr } from './api'
import { imageBase64ToPdfBase64 } from './pdfUtils'

const SESSION_ID = 'rxlens-session-1'

export default function App() {
  const [status, setStatus] = useState('Watching')
  const [structuredState, setStructuredState] = useState(null)
  const [error, setError] = useState(null)
  const [control, setControl] = useState({ ocr_enabled: true, processing: false })
  const [clearTick, setClearTick] = useState(0)
  const [pageId, setPageId] = useState('1')
  const seqRef = useRef(0)
  const wsClientRef = useRef(null)
  const canvasRef = useRef(null)

  useEffect(() => {
    fetchControl(SESSION_ID).then(setControl).catch(() => {})
    const client = connectLiveWs(SESSION_ID, {
      onInit: (msg) => {
        setStructuredState(msg.structured_state ?? null)
        setStatus('Watching')
      },
      onFields: (msg) => {
        setStructuredState(msg.structured_state ?? null)
      },
      onSkipped: (msg) => {
        setStatus(msg.control?.processing ? 'Processing' : 'Watching')
      },
      onError: (msg) => {
        setStatus('Error')
        setError(msg.detail || 'OCR failed')
      },
    })
    wsClientRef.current = client
    return () => {
      client?.close?.()
      wsClientRef.current = null
    }
  }, [])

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
    wsClientRef.current?.clear?.()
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
      const pdfBase64 = await imageBase64ToPdfBase64(snapshot)
      const result = await endConsultation(SESSION_ID, [
        { page_id: pageId, data_base64: pdfBase64, mime: 'application/pdf' },
      ])
      if (result?.success) {
        setStructuredState(result.data ?? null)
        setStatus('Ended')
        wsClientRef.current?.close?.()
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
      imageBase64ToPdfBase64(base64Png).then((pdfBase64) => {
        seqRef.current += 1
        wsClientRef.current?.sendFrame?.({
          pageId,
          seq: seqRef.current,
          mime: 'application/pdf',
          dataBase64: pdfBase64,
        })
      }).catch((err) => {
        setError('PDF conversion failed')
        setStatus('Error')
      })
    }
  }, [pageId])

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
              className="control-button control-button-primary"
              onClick={handleEndConsultation}
            >
              End consultation
            </button>
          </div>
          <Canvas
            ref={canvasRef}
            sessionId={SESSION_ID}
            ocrEnabled={control.ocr_enabled}
            clearTick={clearTick}
            onStatus={setStatus}
            onError={setError}
            onFrame={onFrame}
          />
        </div>
        <div className="right-panel">
          <ExtractedFieldsPanel structuredState={structuredState} />
        </div>
      </main>
    </>
  )
}
