import React from 'react'

const CONSULTATION_FIELDS = [
  { key: 'chief_complaints', label: 'Chief Complaints', multiline: true },
  { key: 'medical_history', label: 'Medical History', multiline: true },
  { key: 'diagnosis', label: 'Diagnosis' },
  {
    key: 'medications',
    label: 'Medications (name, dose, schedule; comma-separated if several)',
  },
  { key: 'tests_required', label: 'Tests Required' },
  { key: 'imaging_required', label: 'Imaging Required' },
  { key: 'vaccines_required', label: 'Vaccines Required' },
  { key: 'womens_health', label: "Women's Health" },
  { key: 'chronic_illness_lifestyle', label: 'Chronic Illness & Lifestyle' },
  {
    key: 'previous_medications',
    label: 'Previous medications (comma-separated with dose if shown)',
  },
  { key: 'previous_medical_procedure', label: 'Previous Medical Procedure' },
  { key: 'allergy_details', label: 'Allergy Details' },
  { key: 'family_history', label: 'Family History' },
  { key: 'advice', label: 'Advice' },
  { key: 'next_visit_in', label: 'Next Visit in' },
  { key: 'refer_to_doctor', label: 'Refer to Doctor' },
  { key: 'refer_to_hospital', label: 'Refer to Hospital' },
]

const fieldStyle = {
  marginBottom: 16,
}
const labelStyle = {
  display: 'block',
  fontSize: 13,
  fontWeight: 500,
  color: '#5a5a6e',
  marginBottom: 6,
}
const valueStyle = {
  width: '100%',
  minHeight: 36,
  padding: '10px 12px',
  fontSize: 14,
  lineHeight: 1.5,
  color: '#1a1a1a',
  background: '#f8f8f8',
  border: '1px solid #ddd',
  borderRadius: 6,
  boxSizing: 'border-box',
  whiteSpace: 'pre-wrap',
  wordBreak: 'break-word',
}
const valueStyleMultiline = {
  ...valueStyle,
  minHeight: 80,
}
const emptyStyle = {
  ...valueStyle,
  color: '#999',
}

export default function ExtractedFieldsPanel({ structuredState }) {
  const root = structuredState || {}
  const ai = root.AI || root || {}
  const visitpad = root.visitpad || null

  return (
    <div className="panel" style={{ marginTop: 16 }}>
      <h2 style={{ marginTop: 0 }}>AI extracted fields (live)</h2>
      <div
        className="card"
        style={{
          padding: 16,
          background: '#fafafa',
          borderRadius: 8,
          border: '1px solid #e0e0e0',
        }}
      >
        {CONSULTATION_FIELDS.map(({ key, label, multiline }) => {
          const value = (ai[key] || '').trim()
          const isEmpty = !value
          return (
            <div key={key} style={fieldStyle}>
              <label style={labelStyle}>{label}</label>
              <div
                style={
                  multiline
                    ? isEmpty
                      ? { ...valueStyleMultiline, ...emptyStyle }
                      : { ...valueStyleMultiline }
                    : isEmpty
                      ? { ...valueStyle, ...emptyStyle }
                      : valueStyle
                }
              >
                {isEmpty ? '—' : value}
              </div>
            </div>
          )
        })}
      </div>

      <h2 style={{ marginTop: 18 }}>Visitpad fields (structured)</h2>
      <div
        className="card"
        style={{
          padding: 16,
          background: '#fafafa',
          borderRadius: 8,
          border: '1px solid #e0e0e0',
        }}
      >
        {!visitpad ? (
          <div style={emptyStyle}>—</div>
        ) : (
          <pre
            style={{
              margin: 0,
              fontSize: 12,
              lineHeight: 1.4,
              padding: '10px 12px',
              borderRadius: 6,
              border: '1px solid #ddd',
              background: '#f8f8f8',
              whiteSpace: 'pre-wrap',
              wordBreak: 'break-word',
            }}
          >
            {JSON.stringify(visitpad, null, 2)}
          </pre>
        )}
      </div>
    </div>
  )
}
