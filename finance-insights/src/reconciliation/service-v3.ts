import { derivePayeePatternRefV1 } from '../projection/payee-patterns-v1.js';
import { BILL_MATCH_AMBIGUITY_GAP_BASIS_POINTS_V1, BILL_MATCH_MINIMUM_SCORE_BASIS_POINTS_V1, compareBillMatchCandidatesV1, defaultBillAmountToleranceMinorV1, scoreBillMatchCandidateV1 } from './service-v1.js';
import { parseBillMatchResponseV3, type BillMatchRequestV3 } from './contracts-v3.js';
import { type BillMatchSearchContextV2 } from './contracts-v2.js';
import { type BillMatchTransactionV2 } from './service-v2.js';

export function rankBillMatchCandidatesV3(
  request: BillMatchRequestV3,
  transactions: readonly BillMatchTransactionV2[],
  context: Omit<BillMatchSearchContextV2, 'amountToleranceMinor' | 'candidatePoolSize'>,
  identityNamespace: Uint8Array
) {
  const anchor = request.dueDate ?? request.billDate;
  if (!anchor) throw new Error('validated request must have a date anchor');
  const tolerance = request.amountToleranceMinor ?? defaultBillAmountToleranceMinorV1(request.expectedAmountMinor);
  const reviewed = new Set(request.reviewedPayeeRefs);
  const excluded = new Set(request.search.excludedTransactionRefs);
  const scoringRequest = {
    contractVersion: '1.0' as const,
    billRef: request.billRef,
    amountMinor: request.expectedAmountMinor,
    currency: request.currency,
    dueDate: anchor,
    payeeName: request.payee,
    dateWindowDays: request.dateWindowDays,
    amountToleranceMinor: tolerance,
    candidateLimit: 1,
  };
  const ranked = transactions.filter((item) => !excluded.has(item.transactionRef)).map((item) => {
    const payeeRef = request.connectorRef === undefined
      ? null
      : derivePayeePatternRefV1(identityNamespace, request.connectorRef, item.merchantName);
    const reviewedPayeeMatch = payeeRef !== null && reviewed.has(payeeRef);
    const score = scoreBillMatchCandidateV1(
      scoringRequest,
      reviewedPayeeMatch ? { ...item, merchantName: request.payee } : item,
      tolerance
    );
    return { item, score, payeeRef, reviewedPayeeMatch };
  }).filter(({ score }) => score.scoreBasisPoints > 0)
    .sort((a, b) => compareBillMatchCandidatesV1(a.score, b.score));
  const first = ranked[0]?.score;
  const second = ranked[1]?.score;
  const decisive = !!first && first.scoreBasisPoints >= BILL_MATCH_MINIMUM_SCORE_BASIS_POINTS_V1 &&
    (!second || second.scoreBasisPoints < BILL_MATCH_MINIMUM_SCORE_BASIS_POINTS_V1 ||
      first.scoreBasisPoints - second.scoreBasisPoints >= BILL_MATCH_AMBIGUITY_GAP_BASIS_POINTS_V1);
  const disposition = !first ? 'noCandidates' as const
    : first.scoreBasisPoints < BILL_MATCH_MINIMUM_SCORE_BASIS_POINTS_V1 ? 'belowThreshold' as const
      : decisive ? 'suggested' as const : 'ambiguous' as const;
  const candidates = ranked.slice(0, request.search.candidateLimit).map(({ item, score, payeeRef, reviewedPayeeMatch }, index, items) => ({
    rank: index + 1,
    transactionRef: score.transactionRef,
    transactionDate: score.transactionDate,
    transactionState: score.transactionState,
    payee: item.payee,
    payeeRef,
    reviewedPayeeMatch,
    amountMinor: Math.abs(item.amountMinor),
    currency: request.currency,
    accountDisplayName: item.accountDisplayName,
    accountLastFour: item.accountLastFour,
    scoreBasisPoints: score.scoreBasisPoints,
    confidence: score.confidence,
    scoreGapBasisPoints: items[index + 1] ? score.scoreBasisPoints - items[index + 1]!.score.scoreBasisPoints : null,
    signals: score.signals,
    ...(request.receiptEvidence ? {
      receiptAssociation: {
        status: request.receiptEvidence.transactionRef === score.transactionRef ? 'linked' as const : 'differentTransaction' as const,
        observedAt: request.receiptEvidence.observedAt,
      },
    } : {}),
  }));
  return {
    decisive,
    response: parseBillMatchResponseV3({
      contractVersion: '3.0',
      requestRef: request.requestRef,
      billRef: request.billRef,
      disposition,
      advisoryTransactionRef: decisive ? first!.transactionRef : null,
      candidates,
      searchContext: {
        ...context,
        mode: request.search.mode,
        amountToleranceMinor: tolerance,
        searchAmountMinor: request.search.amountMinor ?? request.expectedAmountMinor,
        searchAmountToleranceMinor: request.search.amountToleranceMinor ?? tolerance,
        scoringAmountMinor: request.expectedAmountMinor,
        resultLimit: request.search.candidateLimit,
        resultsTruncated: ranked.length > candidates.length,
        candidatePoolSize: transactions.filter((item) => !excluded.has(item.transactionRef)).length,
      },
    }),
  };
}
