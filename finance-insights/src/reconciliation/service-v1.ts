import {
  type BillMatchCandidateV1,
  type BillMatchRequestV1,
  type BillMatchResponseV1,
  type BillMatchSignalV1,
  parseBillMatchResponseV1,
} from './contracts-v1.js';

export interface BillMatchTransactionV1 {
  transactionRef: string;
  occurredOn: string;
  amountMinor: number;
  merchantName: string;
  accountRef: string;
  pending: boolean;
}

export const BILL_MATCH_MINIMUM_SCORE_BASIS_POINTS_V1 = 7_000;
export const BILL_MATCH_AMBIGUITY_GAP_BASIS_POINTS_V1 = 500;

const AMOUNT_MAXIMUM = 4_000;
const DATE_MAXIMUM = 2_000;
const PAYEE_MAXIMUM = 3_500;
const ACCOUNT_MAXIMUM = 500;

export function defaultBillAmountToleranceMinorV1(amountMinor: number): number {
  return Math.max(100, Math.round(amountMinor * 0.02));
}

export function rankBillMatchCandidatesV1(
  request: BillMatchRequestV1,
  transactions: readonly BillMatchTransactionV1[]
): BillMatchResponseV1 {
  const amountTolerance =
    request.amountToleranceMinor ??
    defaultBillAmountToleranceMinorV1(request.amountMinor);
  const rankedCandidates = transactions
    .map((transaction) => scoreBillMatchCandidateV1(request, transaction, amountTolerance))
    .filter((candidate) => candidate.scoreBasisPoints > 0)
    .sort(compareBillMatchCandidatesV1);
  const candidates = rankedCandidates.slice(0, request.candidateLimit);
  const first = rankedCandidates[0];
  const second = rankedCandidates[1];

  if (
    !first ||
    first.scoreBasisPoints < BILL_MATCH_MINIMUM_SCORE_BASIS_POINTS_V1
  ) {
    return response(request, 'noMatch', 'unmatched', null, candidates);
  }
  if (
    second &&
    second.scoreBasisPoints >= BILL_MATCH_MINIMUM_SCORE_BASIS_POINTS_V1 &&
    first.scoreBasisPoints - second.scoreBasisPoints <
      BILL_MATCH_AMBIGUITY_GAP_BASIS_POINTS_V1
  ) {
    return response(request, 'ambiguous', 'ambiguous', null, candidates);
  }
  return response(
    request,
    'matched',
    first.transactionState === 'pending' ? 'pending' : 'paid',
    first.transactionRef,
    candidates
  );
}

export function scoreBillMatchCandidateV1(
  request: BillMatchRequestV1,
  transaction: BillMatchTransactionV1,
  amountTolerance: number
): BillMatchCandidateV1 {
  const amountDelta = Math.abs(
    Math.abs(transaction.amountMinor) - request.amountMinor
  );
  const amountContribution =
    amountDelta === 0
      ? AMOUNT_MAXIMUM
      : amountTolerance > 0 && amountDelta <= amountTolerance
        ? Math.max(
            1,
            Math.round(AMOUNT_MAXIMUM * (1 - amountDelta / (amountTolerance + 1)))
          )
        : 0;
  const dateDelta = calendarDayDelta(request.dueDate, transaction.occurredOn);
  const dateContribution =
    dateDelta === 0
      ? DATE_MAXIMUM
      : request.dateWindowDays > 0 && dateDelta <= request.dateWindowDays
        ? Math.max(
            1,
            Math.round(
              DATE_MAXIMUM * (1 - dateDelta / (request.dateWindowDays + 1))
            )
          )
        : 0;
  const payeeSimilarity = tokenSimilarity(
    request.payeeName,
    transaction.merchantName
  );
  const payeeContribution = Math.round(PAYEE_MAXIMUM * payeeSimilarity);
  const accountContribution =
    request.accountRef === undefined
      ? ACCOUNT_MAXIMUM
      : request.accountRef === transaction.accountRef
        ? ACCOUNT_MAXIMUM
        : 0;
  const scoreBasisPoints =
    amountContribution +
    dateContribution +
    payeeContribution +
    accountContribution;

  return {
    transactionRef: transaction.transactionRef,
    transactionDate: transaction.occurredOn,
    transactionState: transaction.pending ? 'pending' : 'posted',
    scoreBasisPoints,
    confidence:
      scoreBasisPoints >= 9_000
        ? 'high'
        : scoreBasisPoints >= BILL_MATCH_MINIMUM_SCORE_BASIS_POINTS_V1
          ? 'medium'
          : 'low',
    signals: [
      signal('amount', amountContribution, AMOUNT_MAXIMUM, amountDelta === 0),
      signal('date', dateContribution, DATE_MAXIMUM, dateDelta === 0),
      signal('payee', payeeContribution, PAYEE_MAXIMUM, payeeSimilarity === 1),
      request.accountRef === undefined
        ? {
            kind: 'account',
            strength: 'notProvided',
            contributionBasisPoints: accountContribution,
          }
        : signal(
            'account',
            accountContribution,
            ACCOUNT_MAXIMUM,
            request.accountRef === transaction.accountRef
          ),
    ],
  };
}

function response(
  request: BillMatchRequestV1,
  matchStatus: BillMatchResponseV1['matchStatus'],
  paymentStatus: BillMatchResponseV1['paymentStatus'],
  selectedTransactionRef: string | null,
  candidates: readonly BillMatchCandidateV1[]
): BillMatchResponseV1 {
  return parseBillMatchResponseV1({
    contractVersion: request.contractVersion,
    billRef: request.billRef,
    matchStatus,
    paymentStatus,
    selectedTransactionRef,
    candidates,
  });
}

function signal(
  kind: BillMatchSignalV1['kind'],
  contributionBasisPoints: number,
  maximum: number,
  exact: boolean
): BillMatchSignalV1 {
  return {
    kind,
    strength: exact
      ? 'exact'
      : contributionBasisPoints === 0
        ? 'none'
        : contributionBasisPoints >= maximum * 0.7
          ? 'strong'
          : 'partial',
    contributionBasisPoints,
  };
}

export function compareBillMatchCandidatesV1(
  left: BillMatchCandidateV1,
  right: BillMatchCandidateV1
): number {
  return (
    right.scoreBasisPoints - left.scoreBasisPoints ||
    left.transactionDate.localeCompare(right.transactionDate) ||
    left.transactionRef.localeCompare(right.transactionRef)
  );
}

function calendarDayDelta(left: string, right: string): number {
  return Math.abs(
    (Date.parse(`${left}T00:00:00Z`) - Date.parse(`${right}T00:00:00Z`)) /
      86_400_000
  );
}

function tokenSimilarity(left: string, right: string): number {
  const leftTokens = normalizedTokens(left);
  const rightTokens = normalizedTokens(right);
  if (leftTokens.length === 0 || rightTokens.length === 0) return 0;
  if (leftTokens.join(' ') === rightTokens.join(' ')) return 1;

  const pairs = leftTokens.flatMap((leftToken, leftIndex) =>
    rightTokens.map((rightToken, rightIndex) => ({
      leftIndex,
      rightIndex,
      similarity: wordSimilarity(leftToken, rightToken),
    }))
  );
  pairs.sort(
    (leftPair, rightPair) =>
      rightPair.similarity - leftPair.similarity ||
      leftPair.leftIndex - rightPair.leftIndex ||
      leftPair.rightIndex - rightPair.rightIndex
  );
  const usedLeft = new Set<number>();
  const usedRight = new Set<number>();
  let intersection = 0;
  for (const pair of pairs) {
    if (pair.similarity === 0) break;
    if (usedLeft.has(pair.leftIndex) || usedRight.has(pair.rightIndex)) continue;
    usedLeft.add(pair.leftIndex);
    usedRight.add(pair.rightIndex);
    intersection += pair.similarity;
  }
  return intersection / (leftTokens.length + rightTokens.length - intersection);
}

function wordSimilarity(left: string, right: string): number {
  if (left === right) return 1;
  const shorter = left.length <= right.length ? left : right;
  const longer = left.length <= right.length ? right : left;
  if (
    shorter.length >= 4 &&
    longer.startsWith(shorter) &&
    shorter.length / longer.length >= 0.7
  ) {
    return Math.min(0.95, shorter.length / longer.length);
  }
  if (
    shorter.length < 5 ||
    longer.length - shorter.length > 1 ||
    shorter[0] !== longer[0]
  ) {
    return 0;
  }
  let shortIndex = 0;
  let longIndex = 0;
  let edits = 0;
  while (shortIndex < shorter.length && longIndex < longer.length) {
    if (shorter[shortIndex] === longer[longIndex]) {
      shortIndex++;
      longIndex++;
    } else {
      edits++;
      if (edits > 1) return 0;
      if (shorter.length === longer.length) shortIndex++;
      longIndex++;
    }
  }
  edits += longer.length - longIndex;
  return edits === 1 ? Math.min(0.95, 1 - 1 / longer.length) : 0;
}

function normalizedTokens(value: string): string[] {
  return [
    ...new Set(
      value
        .normalize('NFKD')
        .toLocaleLowerCase('en-US')
        .replace(/(?<=\p{Script=Latin})\p{M}+/gu, '')
        .replace(/[^\p{L}\p{M}\p{N}]+/gu, ' ')
        .trim()
        .split(/\s+/)
        .filter(Boolean)
    ),
  ].sort();
}
