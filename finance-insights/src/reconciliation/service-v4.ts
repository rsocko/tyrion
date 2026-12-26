import { parseBillMatchResponseV4, type BillMatchRequestV4 } from './contracts-v4.js';
import { rankBillMatchCandidatesV3 } from './service-v3.js';
import { type BillMatchSearchContextV2 } from './contracts-v2.js';
import { type BillMatchTransactionV2 } from './service-v2.js';

const CHECK_NUMBER_PATTERN = /(?:^|[^A-Z0-9])CHECK(?:\s*(?:#|NO\.?)\s*|\s+)([0-9]{1,12})(?=$|[\s,;)\]])/gi;

export function extractCheckNumberIndicatorV4(
  descriptors: readonly { text: string }[] | undefined
): string | null {
  if (descriptors && descriptors.length > 2) return null;
  const indicators = new Set<string>();
  for (const descriptor of descriptors ?? []) {
    if (
      !descriptor ||
      typeof descriptor.text !== 'string' ||
      new TextEncoder().encode(descriptor.text).byteLength > 2048
    ) return null;
    CHECK_NUMBER_PATTERN.lastIndex = 0;
    let match: RegExpExecArray | null;
    while ((match = CHECK_NUMBER_PATTERN.exec(descriptor.text)) !== null) {
      const checkNumber = match[1];
      if (!checkNumber) return null;
      indicators.add(checkNumber);
      if (indicators.size > 1) return null;
    }
  }
  return indicators.values().next().value ?? null;
}

export function rankBillMatchCandidatesV4(
  request: BillMatchRequestV4,
  transactions: readonly BillMatchTransactionV2[],
  context: Omit<BillMatchSearchContextV2, 'amountToleranceMinor' | 'candidatePoolSize'>,
  identityNamespace: Uint8Array
) {
  const ranked = rankBillMatchCandidatesV3(
    { ...request, contractVersion: '3.0' },
    transactions,
    context,
    identityNamespace
  );
  const transactionsByRef = new Map(transactions.map((transaction) => [transaction.transactionRef, transaction]));
  return {
    decisive: ranked.decisive,
    response: parseBillMatchResponseV4({
      ...ranked.response,
      contractVersion: '4.0',
      candidates: ranked.response.candidates.map((candidate) => ({
        ...candidate,
        checkNumberIndicator: extractCheckNumberIndicatorV4(
          transactionsByRef.get(candidate.transactionRef)?.statementDescriptors
        ),
      })),
    }),
  };
}
