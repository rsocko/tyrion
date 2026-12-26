import { describe, expect, it } from 'vitest';
import { derivePayeePatternRefV1, projectPayeePatternsV1 } from '../src/projection/index.js';
import {
  extractCheckNumberIndicatorV4,
  parseBillMatchRequestV3,
  parseBillMatchRequestV4,
  parseBillMatchResponseV4,
  rankBillMatchCandidatesV3,
  rankBillMatchCandidatesV4,
  type BillMatchTransactionV2,
} from '../src/reconciliation/index.js';

const namespace = Buffer.from('invented-payee-pattern-identity-namespace-v1');
const connectorRef = 'connector-invented';
const context = {
  anchorDate: '2026-08-15', windowStart: '2026-07-01', windowEnd: '2026-09-01',
  dateWindowDays: 7, sourceAsOf: '2026-09-01T00:00:00.000Z',
  searchedAt: '2026-09-01T00:01:00.000Z', eligibleAccountCount: 1,
};
const input = {
  contractVersion: '3.0', requestRef: 'request-invented', billRef: 'bill-invented',
  connectorRef, payee: 'Invented Correspondent', expectedAmountMinor: 10000,
  currency: 'USD', dueDate: '2026-08-15', accountScope: 'configuredEligible',
  search: { mode: 'check' },
};
const inputV4 = { ...input, contractVersion: '4.0' };
const transaction = (ref: string, merchantName: string, amountMinor = -10000): BillMatchTransactionV2 => ({
  transactionRef: ref, occurredOn: '2026-08-15', amountMinor, merchantName, payee: merchantName,
  accountRef: 'account-invented', accountDisplayName: 'Invented Account', accountLastFour: null, pending: false,
});

describe('bill matching v3', () => {
  it('uses the exact payee projection identity and scopes reviewed evidence to the connector', () => {
    const projection = projectPayeePatternsV1({
      connectorRef, sourceGeneration: 'generation-invented', sourceAsOf: '2026-09-01T00:00:00.000Z',
      completeness: 'complete',
      transactions: [{ sourceRef: 'source-invented', occurredOn: '2026-08-15', amountMinor: -10000,
        merchantName: '  INVENTED   PAYEE ', categoryRef: null, accountRef: null, isPending: false,
        recurringRef: null, tagRefs: [] }],
      recurring: [],
    }, namespace);
    const payeeRef = projection.payees[0]!.payeeRef;
    expect(derivePayeePatternRefV1(namespace, connectorRef, 'Invented Payee')).toBe(payeeRef);
    const request = parseBillMatchRequestV3({ ...input, reviewedPayeeRefs: [payeeRef] });
    const result = rankBillMatchCandidatesV3(request, [transaction('txn-invented', 'Invented Payee')], context, namespace).response;
    expect(result).toMatchObject({
      disposition: 'suggested', advisoryTransactionRef: 'txn-invented',
      candidates: [{ payeeRef, reviewedPayeeMatch: true, scoreBasisPoints: 10000 }],
    });
    expect(result).not.toHaveProperty('paymentStatus');
    const other = rankBillMatchCandidatesV3({ ...request, connectorRef: 'other-connector' }, [transaction('txn-invented', 'Invented Payee')], context, namespace).response;
    expect(other.candidates[0]?.reviewedPayeeMatch).toBe(false);
    expect(other.candidates[0]!.scoreBasisPoints).toBeLessThan(10000);
  });

  it('excludes dismissed refs before limiting, supports multiple mappings, and scores against the obligation', () => {
    const refs = ['First Payee', 'Second Payee'].map((name) => derivePayeePatternRefV1(namespace, connectorRef, name));
    const request = parseBillMatchRequestV3({
      ...input, reviewedPayeeRefs: refs,
      search: { mode: 'discovery', amountMinor: 15000, candidateLimit: 1, excludedTransactionRefs: ['dismissed'] },
    });
    const result = rankBillMatchCandidatesV3(request, [
      transaction('dismissed', 'First Payee'), transaction('kept', 'Second Payee', -15000),
      transaction('another', 'First Payee', -15000),
    ], context, namespace).response;
    expect(result.candidates[0]).toMatchObject({ transactionRef: 'another', reviewedPayeeMatch: true });
    expect(result.candidates[0]?.signals[0]?.contributionBasisPoints).toBe(0);
    expect(result.searchContext).toMatchObject({ scoringAmountMinor: 10000, searchAmountMinor: 15000, candidatePoolSize: 2, resultsTruncated: true });
    expect(result.disposition).toBe('belowThreshold');
  });

  it('distinguishes no candidates, ambiguous suggestions and pending transaction state', () => {
    const request = parseBillMatchRequestV3(input);
    expect(rankBillMatchCandidatesV3(request, [], context, namespace).response.disposition).toBe('noCandidates');
    const one = { ...transaction('one', input.payee), pending: true };
    const two = transaction('two', input.payee);
    const ambiguous = rankBillMatchCandidatesV3(request, [one, two], context, namespace).response;
    expect(ambiguous.disposition).toBe('ambiguous');
    expect(ambiguous.advisoryTransactionRef).toBeNull();
    expect(ambiguous.candidates[0]?.transactionState).toBe('pending');
  });

  it.each(['check', 'discovery'] as const)('ranks %s without inventing payee identity', (mode) => {
    const { connectorRef: _connectorRef, ...unmapped } = input;
    const request = parseBillMatchRequestV3({ ...unmapped, search: { mode } });
    const result = rankBillMatchCandidatesV3(request, [transaction('txn-invented', 'Invented Payee')], context, namespace).response;
    const configured = rankBillMatchCandidatesV3(parseBillMatchRequestV3({ ...input, search: { mode } }), [transaction('txn-invented', 'Invented Payee')], context, namespace).response;
    expect(result.candidates[0]).toMatchObject({ payeeRef: null, reviewedPayeeMatch: false });
    expect(result.candidates[0]?.scoreBasisPoints).toBe(configured.candidates[0]?.scoreBasisPoints);
    expect(result.candidates[0]?.signals).toEqual(configured.candidates[0]?.signals);
    expect(configured.candidates[0]?.payeeRef).not.toBeNull();
  });

  it.each(['check', 'discovery'] as const)('supports unmapped v4 %s with a check indicator', (mode) => {
    const { connectorRef: _connectorRef, ...unmapped } = inputV4;
    const request = parseBillMatchRequestV4({ ...unmapped, search: { mode } });
    const item = { ...transaction('txn-invented', 'Invented Payee'), statementDescriptors: [{ text: 'CHECK # 0123' }] };
    const result = rankBillMatchCandidatesV4(request, [item], context, namespace).response;
    expect(result.candidates[0]).toMatchObject({
      payeeRef: null, reviewedPayeeMatch: false, checkNumberIndicator: '0123',
    });
    const payeeRef = derivePayeePatternRefV1(namespace, connectorRef, 'Invented Payee');
    expect(() => parseBillMatchRequestV4({ ...unmapped, reviewedPayeeRefs: [payeeRef], search: { mode } })).toThrow();
  });

  it('validates bounded controls and prevents discovery overrides in ordinary checks', () => {
    expect(() => parseBillMatchRequestV3({ ...input, search: { mode: 'check', amountMinor: 100 } })).toThrow();
    expect(() => parseBillMatchRequestV3({ ...input, search: { mode: 'discovery', candidateLimit: 51 } })).toThrow();
    expect(() => parseBillMatchRequestV3({ ...input, search: { mode: 'discovery', excludedTransactionRefs: Array(101).fill('x') } })).toThrow();
    expect(() => parseBillMatchRequestV3({ ...input, reviewedPayeeRefs: ['not-a-payee-ref'] })).toThrow();
    const { connectorRef: _connectorRef, ...unmapped } = input;
    const payeeRef = derivePayeePatternRefV1(namespace, connectorRef, 'Invented Payee');
    expect(() => parseBillMatchRequestV3({ ...unmapped, reviewedPayeeRefs: [payeeRef] })).toThrow();
    expect(() => parseBillMatchRequestV3({ ...unmapped, connectorRef: null })).toThrow();
  });

  it('adds only a conservative descriptor-derived check indicator in v4', () => {
    expect(extractCheckNumberIndicatorV4([{ text: 'PAYMENT CHECK # 000123' }])).toBe('000123');
    for (const text of [
      'CHECKING ACCOUNT 123',
      'CHECK # 123 and CHECK # 456',
      'CHECK # 1234567890123',
      'CHECK # 123-456',
      'CHECK # ABC',
    ]) {
      expect(extractCheckNumberIndicatorV4([{ text }])).toBeNull();
    }
    expect(extractCheckNumberIndicatorV4([
      { text: 'CHECK # 123' },
      { text: 'CHECK NO. 123' },
    ])).toBe('123');
    expect(extractCheckNumberIndicatorV4([
      { text: 'CHECK # 123' },
      { text: 'CHECK NO. 456' },
    ])).toBeNull();
    expect(extractCheckNumberIndicatorV4([
      { text: 'CHECK # 123' },
      { text: 'OTHER' },
      { text: 'OTHER' },
    ])).toBeNull();
    expect(() => parseBillMatchRequestV4({
      ...inputV4,
      unnegotiatedField: true,
    })).toThrow();

    const request = parseBillMatchRequestV4(inputV4);
    const descriptorTransaction = {
      ...transaction('txn-with-check', 'Invented Correspondent'),
      statementDescriptors: [{ text: 'BANK CHECK # 000123' }],
    };
    const result = rankBillMatchCandidatesV4(
      request,
      [descriptorTransaction],
      context,
      namespace
    ).response;
    expect(result.contractVersion).toBe('4.0');
    expect(result.candidates[0]?.checkNumberIndicator).toBe('000123');

    const withoutDescriptor = rankBillMatchCandidatesV4(
      request,
      [transaction('txn-without-check', 'Invented Correspondent')],
      context,
      namespace
    ).response;
    expect(withoutDescriptor.candidates[0]?.checkNumberIndicator).toBeNull();
    const responseWithoutIndicator = structuredClone(withoutDescriptor);
    const candidateWithoutIndicator = responseWithoutIndicator.candidates[0];
    if (candidateWithoutIndicator) delete candidateWithoutIndicator.checkNumberIndicator;
    expect(() => parseBillMatchResponseV4(responseWithoutIndicator)).toThrow();

    const v3 = rankBillMatchCandidatesV3(
      parseBillMatchRequestV3(input),
      [descriptorTransaction],
      context,
      namespace
    ).response;
    expect(v3.candidates[0]).not.toHaveProperty('checkNumberIndicator');
  });
});
