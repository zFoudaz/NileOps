import React, { useState } from 'react';
import { ChevronDown, ChevronUp, Loader2 } from 'lucide-react';
import { Card } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import type { DocumentVerification, VerificationCheckItem } from '@/types';
import {
  DOCUMENT_TYPE_LABELS,
  VERIFICATION_FIELD_LABELS,
  VERIFICATION_LAYER_LABELS,
  VERIFICATION_SUBTYPE_LABELS,
} from '@/lib/constants';
import { cn } from '@/lib/utils';

interface DocumentVerificationCardProps {
  verifications: DocumentVerification[];
  onSelectDocument: (documentId: string) => void;
}

const LTR_KEYS = new Set([
  'national_id',
  'issue_date',
  'hire_date',
  'expiry_date',
  'maturity_date',
  'certificate_number',
]);

const DISPLAY_FIELD_ORDER = [
  'holder_name',
  'national_id',
  'employer_name',
  'job_title',
  'net_salary',
  'average_monthly_salary_deposit',
  'guarantee_amount',
  'certificate_number',
  'issue_date',
  'hire_date',
  'maturity_date',
  'expiry_date',
];

function getVerdictBadgeMeta(dv: DocumentVerification): {
  variant: 'success' | 'destructive' | 'warning' | 'info';
  label: string;
  spinning?: boolean;
} {
  if (dv.status === 'pending' || dv.status === 'running') {
    return { variant: 'info', label: 'جاري الفحص الذكي...', spinning: true };
  }
  if (dv.status === 'failed') {
    return { variant: 'warning', label: '! تعذر إكمال الفحص الآلي' };
  }
  if (dv.verdict === 'accepted') {
    return { variant: 'success', label: '✓ مقبول بالذكاء الاصطناعي' };
  }
  return { variant: 'destructive', label: '✕ مرفوض بالذكاء الاصطناعي' };
}

function getCheckStatusMeta(status: string): {
  variant: 'success' | 'destructive' | 'warning' | 'secondary';
  text: string;
} {
  if (status === 'pass') return { variant: 'success', text: 'ناجح' };
  if (status === 'fail') return { variant: 'destructive', text: 'مرفوض' };
  if (status === 'warn') return { variant: 'warning', text: 'تنبيه' };
  return { variant: 'secondary', text: 'غير منطبق' };
}

function groupChecksByLayer(checks: VerificationCheckItem[]): Array<{
  layer: string;
  title: string;
  items: VerificationCheckItem[];
}> {
  const order = ['visual', 'forensics', 'dates', 'math_policy', 'cross_doc'];
  const byLayer: Record<string, VerificationCheckItem[]> = {};
  for (const item of checks || []) {
    const key = item.layer || 'other';
    if (!byLayer[key]) byLayer[key] = [];
    byLayer[key].push(item);
  }
  const orderedKeys = [
    ...order.filter((k) => byLayer[k]?.length),
    ...Object.keys(byLayer).filter((k) => !order.includes(k)),
  ];
  return orderedKeys.map((k) => ({
    layer: k,
    title: VERIFICATION_LAYER_LABELS[k] || k,
    items: byLayer[k],
  }));
}

export const DocumentVerificationCard: React.FC<DocumentVerificationCardProps> = ({
  verifications,
  onSelectDocument,
}) => {
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});

  if (!verifications || verifications.length === 0) return null;

  const toggleExpanded = (id: string) => {
    setExpandedIds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  return (
    <Card className="p-5 space-y-4">
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <b className="text-[15px]">الفحص الذكي للمستندات المالية والضمانات</b>
        <span className="text-[12px] text-[var(--mut)]">
          توصية آلية مساعدة للموظف قبل التحقق الخارجي
        </span>
      </div>

      <div className="space-y-4">
        {verifications.map((dv) => {
          const docLabel = DOCUMENT_TYPE_LABELS[dv.document_type] || dv.document_type;
          const subtypeLabel = dv.detected_subtype
            ? VERIFICATION_SUBTYPE_LABELS[dv.detected_subtype] || dv.detected_subtype
            : null;
          const badgeMeta = getVerdictBadgeMeta(dv);
          const isExpanded = Boolean(expandedIds[dv.id]);

          const extracted = dv.extracted_fields || {};
          const displayFields = DISPLAY_FIELD_ORDER.filter(
            (key) => extracted[key] !== undefined && extracted[key] !== null && String(extracted[key]).trim() !== ''
          );
          const groupedChecks = groupChecksByLayer(dv.checks || []);

          return (
            <div
              key={dv.id}
              className="rounded-[12px] border border-[var(--line)] bg-[var(--bg)]/45 p-4 space-y-3"
            >
              {/* Header row */}
              <div className="flex items-start justify-between gap-3 flex-wrap">
                <div className="space-y-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    <span className="text-[14px] font-bold text-[var(--ink)]">{docLabel}</span>
                    {subtypeLabel && (
                      <Badge variant="outline" className="text-[12px]">
                        {subtypeLabel}
                      </Badge>
                    )}
                  </div>
                  <button
                    type="button"
                    onClick={() => onSelectDocument(dv.document_id)}
                    className="text-[12px] text-[var(--teal)] underline cursor-pointer bg-transparent border-0 p-0"
                  >
                    عرض الصورة في المعاينة
                  </button>
                </div>

                <Badge variant={badgeMeta.variant}>
                  {badgeMeta.spinning && (
                    <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                  )}
                  <span>{badgeMeta.label}</span>
                </Badge>
              </div>

              {/* AI Explanation Paragraph or In-Progress / Error State */}
              {(dv.status === 'pending' || dv.status === 'running') && (
                <div className="rounded-[10px] border border-[var(--teal)]/40 bg-[var(--in-bg)] px-3.5 py-2.5 text-[13px] text-[var(--teal)]">
                  يقوم وكيل الفحص الذكي حالياً بمراجعة المستند بصرياً والتحقق من التواريخ والحسابات والمطابقة...
                </div>
              )}

              {dv.status === 'failed' && (
                <div className="rounded-[10px] border border-[var(--warn)] bg-[var(--warn-bg)] px-3.5 py-2.5 text-[13px] text-[var(--warn-ink)]">
                  {dv.error_message || 'تعذر إكمال الفحص الذكي للمستند. يرجى مراجعة المستند يدوياً.'}
                </div>
              )}

              {dv.status === 'completed' && dv.summary_ar && (
                <div
                  className={cn(
                    'rounded-[10px] border px-3.5 py-3 text-[13.5px] leading-relaxed',
                    dv.verdict === 'accepted'
                      ? 'border-[var(--ok)]/50 bg-[var(--ok-bg)] text-[var(--ink)]'
                      : 'border-[var(--bad)]/50 bg-[var(--bad-bg)] text-[var(--ink)]'
                  )}
                >
                  <div className="text-[12px] font-bold mb-1 text-[var(--mut)]">
                    ملخص قرار الذكاء الاصطناعي:
                  </div>
                  <p className="m-0">{dv.summary_ar}</p>
                </div>
              )}

              {/* Soft Warnings */}
              {dv.warnings && dv.warnings.length > 0 && (
                <div className="rounded-[10px] border border-[var(--warn)]/60 bg-[var(--warn-bg)] px-3.5 py-2.5 space-y-1">
                  <div className="text-[12px] font-bold text-[var(--warn-ink)]">تنبيهات للمراجعة:</div>
                  <ul className="m-0 pr-4 text-[13px] text-[var(--warn-ink)] space-y-0.5">
                    {dv.warnings.map((w, idx) => (
                      <li key={idx}>{w}</li>
                    ))}
                  </ul>
                </div>
              )}

              {/* Compact Key Extracted Fields */}
              {displayFields.length > 0 && (
                <div className="grid grid-cols-2 sm:grid-cols-3 gap-2.5 pt-2 border-t border-[var(--line)] text-[12.5px]">
                  {displayFields.map((key) => {
                    const rawVal = extracted[key];
                    const label = VERIFICATION_FIELD_LABELS[key] || key;
                    const isLtr = LTR_KEYS.has(key);
                    return (
                      <div key={key}>
                        <span className="text-[var(--mut)] block text-[11.5px]">{label}</span>
                        <b className={cn('text-[var(--ink)]', isLtr && 'ltr inline-block')}>
                          {String(rawVal)}
                        </b>
                      </div>
                    );
                  })}
                </div>
              )}

              {/* Collapsible 4-layer Checks + Out-of-Band Checklist */}
              {(groupedChecks.length > 0 || (dv.out_of_band_checklist && dv.out_of_band_checklist.length > 0)) && (
                <div className="pt-1">
                  <button
                    type="button"
                    onClick={() => toggleExpanded(dv.id)}
                    className="inline-flex items-center gap-1.5 text-[12.5px] font-semibold text-[var(--teal)] bg-transparent border-0 p-0 cursor-pointer"
                  >
                    {isExpanded ? (
                      <>
                        <ChevronUp className="h-4 w-4" aria-hidden="true" />
                        <span>إخفاء تفاصيل الفحص وقائمة التحقق اليدوي</span>
                      </>
                    ) : (
                      <>
                        <ChevronDown className="h-4 w-4" aria-hidden="true" />
                        <span>عرض تفاصيل الفحص وقائمة التحقق اليدوي</span>
                      </>
                    )}
                  </button>

                  {isExpanded && (
                    <div className="mt-3 space-y-3 pt-3 border-t border-[var(--line)]">
                      {groupedChecks.map((group) => (
                        <div key={group.layer} className="space-y-1.5">
                          <div className="text-[12.5px] font-bold text-[var(--ink)]">
                            {group.title}
                          </div>
                          <div className="space-y-1">
                            {group.items.map((item, idx) => {
                              const meta = getCheckStatusMeta(item.status);
                              return (
                                <div
                                  key={`${item.name}-${idx}`}
                                  className="flex items-start justify-between gap-2 text-[12.5px] py-1 border-b border-[var(--line)]/60 last:border-b-0"
                                >
                                  <span className="text-[var(--ink)] leading-snug">{item.reason}</span>
                                  <Badge variant={meta.variant} className="text-[11px] py-0 px-2 shrink-0">
                                    {meta.text}
                                  </Badge>
                                </div>
                              );
                            })}
                          </div>
                        </div>
                      ))}

                      {dv.out_of_band_checklist && dv.out_of_band_checklist.length > 0 && (
                        <div className="rounded-[10px] border border-[var(--line)] bg-[var(--card)] p-3 space-y-1.5">
                          <div className="text-[12.5px] font-bold text-[var(--teal)]">
                            قائمة التحقق اليدوي للموظف (خارج المستند):
                          </div>
                          <ul className="m-0 pr-4 text-[12.5px] text-[var(--ink)] space-y-1">
                            {dv.out_of_band_checklist.map((step, idx) => (
                              <li key={idx}>{step}</li>
                            ))}
                          </ul>
                        </div>
                      )}

                      {(dv.tools_used?.length > 0 || dv.model_name) && (
                        <div className="text-[11px] text-[var(--mut)] flex items-center justify-between gap-2 flex-wrap">
                          {dv.tools_used?.length > 0 && (
                            <span>الأدوات: <span className="ltr">{dv.tools_used.join(', ')}</span></span>
                          )}
                          {dv.model_name && (
                            <span>النموذج: <span className="ltr">{dv.model_name}</span></span>
                          )}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </Card>
  );
};
