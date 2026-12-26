import { describe, expect, it } from 'vitest';
import {
  parseBillMatchRequestV1,
  parseBillMatchResponseV1,
  rankBillMatchCandidatesV1,
  type BillMatchRequestV1,
  type BillMatchTransactionV1,
} from '../src/reconciliation/index.js';

const request = (): BillMatchRequestV1 =>
  parseBillMatchRequestV1({
    contractVersion: '1.0',
    billRef: 'bill-invented-utility-2026-08',
    amountMinor: 12_345,
    currency: 'USD',
    dueDate: '2026-08-15',
    payeeName: 'Invented Utility Company',
    accountRef: 'account-invented-checking',
    dateWindowDays: 7,
    amountToleranceMinor: 250,
    candidateLimit: 5,
  });

const transaction = (
  overrides: Partial<BillMatchTransactionV1> = {}
): BillMatchTransactionV1 => ({
  transactionRef: 'transaction-invented-a',
  occurredOn: '2026-08-15',
  amountMinor: -12_345,
  merchantName: 'Invented Utility Company',
  accountRef: 'account-invented-checking',
  pending: false,
  ...overrides,
});

describe('bill matching v1', () => {
  it('selects an exact posted transaction as paid with explainable signals', () => {
    const result = rankBillMatchCandidatesV1(request(), [transaction()]);

    expect(result).toEqual({
      contractVersion: '1.0',
      billRef: 'bill-invented-utility-2026-08',
      matchStatus: 'matched',
      paymentStatus: 'paid',
      selectedTransactionRef: 'transaction-invented-a',
      candidates: [
        {
          transactionRef: 'transaction-invented-a',
          transactionDate: '2026-08-15',
          transactionState: 'posted',
          scoreBasisPoints: 10_000,
          confidence: 'high',
          signals: [
            {
              kind: 'amount',
              strength: 'exact',
              contributionBasisPoints: 4_000,
            },
            {
              kind: 'date',
              strength: 'exact',
              contributionBasisPoints: 2_000,
            },
            {
              kind: 'payee',
              strength: 'exact',
              contributionBasisPoints: 3_500,
            },
            {
              kind: 'account',
              strength: 'exact',
              contributionBasisPoints: 500,
            },
          ],
        },
      ],
    });
  });

  it('keeps a decisive pending transaction distinct from paid', () => {
    const result = rankBillMatchCandidatesV1(request(), [
      transaction({ pending: true }),
    ]);

    expect(result.matchStatus).toBe('matched');
    expect(result.paymentStatus).toBe('pending');
    expect(result.candidates[0]?.transactionState).toBe('pending');
  });

  it('uses symmetric date proximity to corroborate amount and payee', () => {
    const result = rankBillMatchCandidatesV1(request(), [
      transaction({ transactionRef: 'outside', occurredOn: '2026-08-23' }),
      transaction({ transactionRef: 'after', occurredOn: '2026-08-16' }),
      transaction({ transactionRef: 'before', occurredOn: '2026-08-14' }),
      transaction({ transactionRef: 'exact' }),
      transaction({ transactionRef: 'edge', occurredOn: '2026-08-22' }),
    ]);

    expect(result.candidates.map((candidate) => [
      candidate.transactionRef,
      candidate.scoreBasisPoints,
      candidate.signals[1]?.contributionBasisPoints,
    ])).toEqual([
      ['exact', 10_000, 2_000],
      ['before', 9_750, 1_750],
      ['after', 9_750, 1_750],
      ['edge', 8_250, 250],
      ['outside', 8_000, 0],
    ]);
    expect(result.matchStatus).toBe('ambiguous');
  });

  it('prioritizes exact amount and payee over date without making date proof', () => {
    const result = rankBillMatchCandidatesV1(request(), [
      transaction({ transactionRef: 'all' }),
      transaction({ transactionRef: 'late', occurredOn: '2026-08-23' }),
      transaction({ transactionRef: 'wrong-payee', merchantName: 'Unrelated Merchant' }),
      transaction({ transactionRef: 'wrong-amount', amountMinor: -10_000 }),
    ]);
    expect(result.candidates.map((candidate) => [
      candidate.transactionRef,
      candidate.scoreBasisPoints,
    ])).toEqual([
      ['all', 10_000],
      ['late', 8_000],
      ['wrong-payee', 6_500],
      ['wrong-amount', 6_000],
    ]);
    for (const candidate of result.candidates.slice(2)) {
      expect(rankBillMatchCandidatesV1(request(), [
        transaction(candidate.transactionRef === 'wrong-payee'
          ? { merchantName: 'Unrelated Merchant' }
          : { amountMinor: -10_000 }),
      ]).matchStatus).toBe('noMatch');
    }
  });

  it('awards date credit only on the anchor when the window is zero', () => {
    const result = rankBillMatchCandidatesV1(
      { ...request(), dateWindowDays: 0 },
      [
        transaction({ transactionRef: 'same-day' }),
        transaction({ transactionRef: 'next-day', occurredOn: '2026-08-16' }),
      ]
    );
    expect(result.candidates.map((candidate) => candidate.signals[1]?.contributionBasisPoints))
      .toEqual([2_000, 0]);
  });

  it('retains the amount tolerance decay and exact-only zero tolerance', () => {
    const transactions = [
      transaction({ transactionRef: 'exact' }),
      transaction({ transactionRef: 'half', amountMinor: -12_470 }),
      transaction({ transactionRef: 'edge', amountMinor: -12_595 }),
      transaction({ transactionRef: 'outside', amountMinor: -12_596 }),
    ];
    const result = rankBillMatchCandidatesV1(request(), transactions);
    expect(result.candidates.map((candidate) => [
      candidate.transactionRef,
      candidate.signals[0]?.contributionBasisPoints,
    ])).toEqual([
      ['exact', 4_000],
      ['half', 2_008],
      ['edge', 16],
      ['outside', 0],
    ]);
    const exactOnly = rankBillMatchCandidatesV1(
      { ...request(), amountToleranceMinor: 0 },
      transactions.slice(0, 2)
    );
    expect(exactOnly.candidates.map((candidate) => candidate.signals[0]?.contributionBasisPoints))
      .toEqual([4_000, 0]);
  });

  it('ranks an abbreviated payee above an unrelated merchant', () => {
    const result = rankBillMatchCandidatesV1(
      { ...request(), payeeName: 'Lima Brothers Irrigation' },
      [
        transaction({
          transactionRef: 'transaction-invented-glowbar',
          merchantName: 'Glowbar',
        }),
        transaction({
          transactionRef: 'transaction-invented-lima',
          merchantName: 'Lima Brothers Irrigat',
        }),
      ]
    );

    expect(result.candidates.map((candidate) => candidate.scoreBasisPoints)).toEqual([
      9_364, 6_500,
    ]);
    expect(result.candidates.map((candidate) => candidate.transactionRef)).toEqual([
      'transaction-invented-lima',
      'transaction-invented-glowbar',
    ]);
    expect(result.candidates[0]?.signals[2]).toEqual({
      kind: 'payee',
      strength: 'strong',
      contributionBasisPoints: 2_864,
    });
    expect(result.candidates[1]?.signals[2]?.strength).toBe('none');
  });

  it('distinguishes exact, closer, and less-close payees', () => {
    const result = rankBillMatchCandidatesV1(
      { ...request(), payeeName: 'Lima Brothers Irrigation' },
      [
        transaction({ transactionRef: 'less-close', merchantName: 'Lima Brothers Irrigat' }),
        transaction({ transactionRef: 'closer', merchantName: 'Lima Brothers Irrigati' }),
        transaction({ transactionRef: 'typo', merchantName: 'Lima Brothers Irrigatiom' }),
        transaction({ transactionRef: 'exact', merchantName: 'IRRIGATION, lima brothers' }),
      ]
    );

    expect(result.candidates.map((candidate) => candidate.transactionRef)).toEqual([
      'exact', 'typo', 'closer', 'less-close',
    ]);
    expect(result.candidates.map((candidate) => candidate.scoreBasisPoints)).toEqual([
      10_000, 9_774, 9_562, 9_364,
    ]);
    expect(result.candidates.map((candidate) => candidate.signals[2]?.strength)).toEqual([
      'exact', 'strong', 'strong', 'strong',
    ]);
  });

  it('does not inflate short, unrelated, empty, or reused word matches', () => {
    const cases = [
      { payee: 'Lima', merchant: 'Limo', contribution: 0 },
      { payee: 'Glowbar', merchant: 'Lima', contribution: 0 },
      { payee: '!!!!', merchant: '???', contribution: 0 },
      { payee: 'Alpha Alphabet', merchant: 'Alpha', contribution: 1_750 },
      { payee: 'Irrigation', merchant: 'Irr', contribution: 0 },
      { payee: 'Irrigation', merchant: 'Xrrigation', contribution: 0 },
      { payee: 'Irrigation', merchant: 'Irrigatioz', contribution: 2_864 },
      { payee: 'Utility', merchant: 'Utilty', contribution: 2_625 },
      { payee: 'Utility', merchant: 'Utillity', contribution: 2_722 },
      { payee: 'Utility', merchant: 'Utliity', contribution: 0 },
    ];
    for (const { payee, merchant, contribution } of cases) {
      const result = rankBillMatchCandidatesV1(
        { ...request(), payeeName: payee },
        [transaction({ merchantName: merchant })]
      );
      expect(result.candidates[0]?.signals[2]?.contributionBasisPoints).toBe(
        contribution
      );
      expect(result.candidates[0]?.signals[2]?.strength).not.toBe('exact');
    }
  });

  it('retains Unicode names and normalized accents in exact matching', () => {
    for (const [payee, merchant] of [
      ['東京 電力', '東京 電力'],
      ['Café Utility', 'cafe utility'],
    ]) {
      const result = rankBillMatchCandidatesV1(
        { ...request(), payeeName: payee },
        [transaction({ merchantName: merchant })]
      );
      expect(result.candidates[0]?.signals[2]).toEqual({
        kind: 'payee',
        strength: 'exact',
        contributionBasisPoints: 3_500,
      });
    }
  });

  it('keeps partially overlapping payees below strong strength', () => {
    const result = rankBillMatchCandidatesV1(
      { ...request(), payeeName: 'Invented Utility Company' },
      [transaction({ merchantName: 'Invented Market' })]
    );
    expect(result.candidates[0]?.signals[2]).toEqual({
      kind: 'payee',
      strength: 'partial',
      contributionBasisPoints: 875,
    });
  });

  it('reports ambiguity when two qualifying candidates are too close', () => {
    const result = rankBillMatchCandidatesV1(request(), [
      transaction(),
      transaction({
        transactionRef: 'transaction-invented-b',
        occurredOn: '2026-08-16',
      }),
    ]);

    expect(result.matchStatus).toBe('ambiguous');
    expect(result.paymentStatus).toBe('ambiguous');
    expect(result.selectedTransactionRef).toBeNull();
    expect(result.candidates.map((item) => item.transactionRef)).toEqual([
      'transaction-invented-a',
      'transaction-invented-b',
    ]);
  });

  it('does not let a one-candidate response limit suppress ambiguity', () => {
    const result = rankBillMatchCandidatesV1(
      { ...request(), candidateLimit: 1 },
      [
        transaction(),
        transaction({ transactionRef: 'transaction-invented-b' }),
      ]
    );

    expect(result.matchStatus).toBe('ambiguous');
    expect(result.paymentStatus).toBe('ambiguous');
    expect(result.selectedTransactionRef).toBeNull();
    expect(result.candidates).toHaveLength(1);
  });

  it('reports no match while retaining bounded low-confidence context', () => {
    const result = rankBillMatchCandidatesV1(request(), [
      transaction({
        amountMinor: -10_000,
        merchantName: 'Unrelated Merchant',
        occurredOn: '2026-08-01',
        accountRef: 'account-invented-other',
      }),
    ]);

    expect(result.matchStatus).toBe('noMatch');
    expect(result.paymentStatus).toBe('unmatched');
    expect(result.selectedTransactionRef).toBeNull();
    expect(result.candidates).toHaveLength(0);
  });

  it('sorts equal scores by date then stable transaction reference', () => {
    const result = rankBillMatchCandidatesV1(
      { ...request(), candidateLimit: 2 },
      [
        transaction({
          transactionRef: 'transaction-invented-c',
          occurredOn: '2026-08-16',
        }),
        transaction({
          transactionRef: 'transaction-invented-b',
          occurredOn: '2026-08-14',
        }),
        transaction({
          transactionRef: 'transaction-invented-a',
          occurredOn: '2026-08-14',
        }),
      ]
    );

    expect(result.candidates.map((item) => item.transactionRef)).toEqual([
      'transaction-invented-a',
      'transaction-invented-b',
    ]);
  });

  it('defaults bounded lookup controls and rejects unknown or invalid input', () => {
    const parsed = parseBillMatchRequestV1({
      contractVersion: '1.0',
      billRef: 'bill-invented',
      amountMinor: 1,
      currency: 'USD',
      dueDate: '2026-08-15',
      payeeName: 'Invented Payee',
    });
    expect(parsed.dateWindowDays).toBe(7);
    expect(parsed.candidateLimit).toBe(5);

    expect(() =>
      parseBillMatchRequestV1({
        ...parsed,
        householdId: 'caller-controlled-household',
      })
    ).toThrow('Unrecognized key');
    expect(() =>
      parseBillMatchRequestV1({ ...parsed, amountMinor: -1 })
    ).toThrow('expected number to be >0');
    expect(() =>
      parseBillMatchResponseV1({
        contractVersion: '1.0',
        billRef: parsed.billRef,
        matchStatus: 'matched',
        paymentStatus: 'paid',
        selectedTransactionRef: null,
        candidates: [],
      })
    ).toThrow();
  });
});
