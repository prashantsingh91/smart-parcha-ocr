import React from 'react'

const CONSULTATION_FIELDS = [
  { key: 'chief_complaints', label: 'Chief Complaints', multiline: true },
  { key: 'hospital_name', label: 'Hospital / facility (letterhead)' },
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
      {ai?.parse_error ? (
        <div
          style={{
            marginBottom: 12,
            padding: '10px 12px',
            border: '1px solid #f0c36d',
            background: '#fff7e6',
            color: '#6a4b00',
            borderRadius: 8,
            fontSize: 13,
            lineHeight: 1.4,
            whiteSpace: 'pre-wrap',
          }}
        >
          <strong>Parse warning:</strong> {String(ai.parse_error).slice(0, 500)}
        </div>
      ) : null}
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
          color: '#111827',
        }}
      >
        {(() => {
          const p = visitpad?.prescription
          if (!p) return <div style={emptyStyle}>—</div>

          const Section = ({ title, children }) => (
            <details open style={{ marginBottom: 12 }}>
              <summary style={{ cursor: 'pointer', fontWeight: 600, color: '#333', marginBottom: 8 }}>
                {title}
              </summary>
              {children}
            </details>
          )

          const KV = ({ obj, keys }) => (
            <div style={{ display: 'grid', gridTemplateColumns: '180px 1fr', gap: 8 }}>
              {keys.map((k) => (
                <React.Fragment key={k}>
                  <div style={{ color: '#5a5a6e', fontSize: 13, fontWeight: 500 }}>{k}</div>
                  <div style={{ ...valueStyle, minHeight: 0 }}>
                    {obj?.[k] === null || obj?.[k] === undefined || obj?.[k] === '' ? '—' : String(obj[k])}
                  </div>
                </React.Fragment>
              ))}
            </div>
          )

          const Table = ({ rows, columns }) => {
            const hasRows = Array.isArray(rows) && rows.length > 0
            if (!hasRows) return <div style={emptyStyle}>—</div>
            return (
              <div style={{ overflowX: 'auto' }}>
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13, color: '#111827' }}>
                  <thead>
                    <tr>
                      {columns.map((c) => (
                        <th key={c.key} style={{ textAlign: 'left', padding: '6px 8px', borderBottom: '1px solid #ddd', color: '#5a5a6e' }}>
                          {c.label}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((r, idx) => (
                      <tr key={idx}>
                        {columns.map((c) => (
                          <td key={c.key} style={{ padding: '6px 8px', borderBottom: '1px solid #eee', verticalAlign: 'top', color: '#111827' }}>
                            {r?.[c.key] === null || r?.[c.key] === undefined || r?.[c.key] === '' ? '—' : String(r[c.key])}
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )
          }

          return (
            <>
              <Section title="Vitals">
                <KV
                  obj={{
                    systolic: p?.vitals?.bloodPressure?.systolic,
                    diastolic: p?.vitals?.bloodPressure?.diastolic,
                    pulseRate: p?.vitals?.pulseRate,
                    temperature: p?.vitals?.temperature,
                    oxygenSaturation: p?.vitals?.oxygenSaturation,
                    respiratoryRate: p?.vitals?.respiratoryRate,
                    height: p?.vitals?.height,
                    weight: p?.vitals?.weight,
                    bmi: p?.vitals?.bmi,
                    rbs: p?.vitals?.rbs,
                  }}
                  keys={[
                    'systolic',
                    'diastolic',
                    'pulseRate',
                    'temperature',
                    'oxygenSaturation',
                    'respiratoryRate',
                    'height',
                    'weight',
                    'bmi',
                    'rbs',
                  ]}
                />
              </Section>

              <Section title="Chief complaints">
                <Table
                  rows={p.chiefComplaints}
                  columns={[
                    { key: 'complaint', label: 'Complaint' },
                    { key: 'severity', label: 'Severity' },
                    { key: 'duration', label: 'Duration' },
                    { key: 'durationUnit', label: 'Unit' },
                    { key: 'notes', label: 'Notes' },
                  ]}
                />
              </Section>

              <Section title="Medical history">
                <KV
                  obj={p.medicalHistory}
                  keys={[
                    'chronicIllness',
                    'smokingStatus',
                    'alcoholDrinking',
                    'dietType',
                    'labType',
                    'historyOfPresentIllness',
                  ]}
                />
                <div style={{ height: 12 }} />
                <label style={labelStyle}>Previous medication</label>
                <Table
                  rows={p.medicalHistory?.previousMedication}
                  columns={[
                    { key: 'medicine', label: 'Medicine' },
                    { key: 'strength', label: 'Strength' },
                    { key: 'dose', label: 'Dose' },
                    { key: 'frequency', label: 'Frequency' },
                    { key: 'days', label: 'Days' },
                    { key: 'route', label: 'Route' },
                    { key: 'method', label: 'Method' },
                  ]}
                />
                <div style={{ height: 12 }} />
                <label style={labelStyle}>Previous medical procedure</label>
                <Table
                  rows={p.medicalHistory?.previousMedicalProcedure}
                  columns={[
                    { key: 'procedure', label: 'Procedure' },
                    { key: 'date', label: 'Date' },
                    { key: 'status', label: 'Status' },
                    { key: 'outcome', label: 'Outcome' },
                  ]}
                />
                <div style={{ height: 12 }} />
                <label style={labelStyle}>Allergy details</label>
                <Table
                  rows={p.medicalHistory?.allergyDetails}
                  columns={[
                    { key: 'allergies', label: 'Allergies' },
                    { key: 'reactions', label: 'Reactions' },
                    { key: 'severity', label: 'Severity' },
                  ]}
                />
                <div style={{ height: 12 }} />
                <label style={labelStyle}>Family history</label>
                <Table
                  rows={p.medicalHistory?.familyHistory}
                  columns={[
                    { key: 'memberName', label: 'Member' },
                    { key: 'relationship', label: 'Relationship' },
                    { key: 'condition', label: 'Condition' },
                    { key: 'status', label: 'Status' },
                    { key: 'severity', label: 'Severity' },
                  ]}
                />
              </Section>

              <Section title="Diagnosis">
                <Table rows={p.diagnosis} columns={[{ key: 'notes', label: 'Notes' }, { key: 'certainty', label: 'Certainty' }]} />
              </Section>

              <Section title="Medicines">
                <Table
                  rows={p.medicines}
                  columns={[
                    { key: 'medicine', label: 'Medicine' },
                    { key: 'type', label: 'Type' },
                    { key: 'dosage', label: 'Dosage' },
                    { key: 'frequency', label: 'Frequency' },
                    { key: 'duration', label: 'Duration' },
                    { key: 'sos', label: 'SOS' },
                    { key: 'quantity', label: 'Quantity' },
                    { key: 'route', label: 'Route' },
                    { key: 'method', label: 'Method' },
                  ]}
                />
              </Section>

              <Section title="Tests required">
                <Table
                  rows={p.testsRequired}
                  columns={[
                    { key: 'test', label: 'Test' },
                    { key: 'name', label: 'Name' },
                    { key: 'byWhen', label: 'By when' },
                    { key: 'instructions', label: 'Instructions' },
                    { key: 'status', label: 'Status' },
                  ]}
                />
              </Section>

              <Section title="Imaging required">
                <Table
                  rows={p.imagingRequired}
                  columns={[
                    { key: 'name', label: 'Name' },
                    { key: 'byWhen', label: 'By when' },
                    { key: 'instructions', label: 'Instructions' },
                    { key: 'status', label: 'Status' },
                  ]}
                />
              </Section>

              <Section title="Vaccines required">
                <Table
                  rows={p.vaccinesRequired}
                  columns={[
                    { key: 'name', label: 'Name' },
                    { key: 'byWhen', label: 'By when' },
                    { key: 'instructions', label: 'Instructions' },
                    { key: 'status', label: 'Status' },
                  ]}
                />
              </Section>

              <Section title="Care plan">
                <KV obj={p.carePlan} keys={['advice', 'referTo', 'nextVisit', 'nextVisitUnit']} />
              </Section>

              <Section title="Physical activity">
                <Table
                  rows={p.physicalActivity}
                  columns={[
                    { key: 'stepsCount', label: 'Steps' },
                    { key: 'sleepDuration', label: 'Sleep' },
                    { key: 'caloriesBurned', label: 'Calories' },
                    { key: 'exerciseType', label: 'Exercise type' },
                  ]}
                />
              </Section>

              <Section title="Women's health">
                <KV obj={p.womensHealth} keys={['lmp', 'menarche', 'menopause', 'pregnancyStatus', 'numberOfLivingChildren']} />
              </Section>

              <Section title="Medical procedure">
                <Table rows={p.medicalProcedure} columns={[{ key: 'procedureName', label: 'Procedure' }, { key: 'advisedDate', label: 'Advised date' }]} />
              </Section>

              <Section title="Immunizations">
                <Table
                  rows={p.immunizations}
                  columns={[
                    { key: 'vaccineName', label: 'Vaccine' },
                    { key: 'manufacturer', label: 'Manufacturer' },
                    { key: 'lotNumber', label: 'Lot' },
                    { key: 'dateOfDose', label: 'Date' },
                    { key: 'doseNumber', label: 'Dose #' },
                    { key: 'nextDueDoseDate', label: 'Next due' },
                    { key: 'notes', label: 'Notes' },
                    { key: 'lastImmunizationPerformedBy', label: 'Performed by' },
                  ]}
                />
              </Section>
            </>
          )
        })()}
      </div>
    </div>
  )
}
