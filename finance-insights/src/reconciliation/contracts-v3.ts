import { z } from 'zod';
import { calendarDateSchema, parseContractV1, sourceReferenceSchema } from '../contracts/primitives.js';
import { payeeRefSchema } from '../contracts/payee-patterns-v1.js';
import { billMatchCandidateSchemaV2, billMatchRequestFieldsV2, billMatchSearchContextSchemaV2 } from './contracts-v2.js';

const { contractVersion: _version, candidateLimit: _limit, ...billFields } = billMatchRequestFieldsV2;

export const billMatchRequestFieldsV3 = {
  ...billFields,
  contractVersion: z.literal('3.0'),
  connectorRef: sourceReferenceSchema.optional(),
  reviewedPayeeRefs: z.array(payeeRefSchema).max(50).default([]),
  search: z.strictObject({
    mode: z.enum(['check', 'discovery']),
    startDate: calendarDateSchema.optional(),
    endDate: calendarDateSchema.optional(),
    amountMinor: z.number().int().safe().positive().max(100_000_000_000).optional(),
    amountToleranceMinor: z.number().int().safe().min(0).max(1_000_000).optional(),
    candidateLimit: z.number().int().min(1).max(50).default(20),
    excludedTransactionRefs: z.array(sourceReferenceSchema).max(100).default([]),
  }),
};

export function refineBillMatchRequestV3(
  value: {
    dueDate?: string;
    billDate?: string;
    connectorRef?: string;
    reviewedPayeeRefs: string[];
    search: {
      mode: 'check' | 'discovery';
      startDate?: string;
      endDate?: string;
      amountMinor?: number;
      amountToleranceMinor?: number;
    };
  },
  context: z.RefinementCtx
) {
  if (value.reviewedPayeeRefs.length > 0 && value.connectorRef === undefined) {
    context.addIssue({ code: 'custom', path: ['connectorRef'], message: 'connectorRef is required for reviewed payee references' });
  }
  if (!value.dueDate && !value.billDate) {
    context.addIssue({ code: 'custom', path: ['dueDate'], message: 'dueDate or billDate is required' });
  }
  if (value.search.mode === 'check' &&
      (value.search.startDate !== undefined || value.search.endDate !== undefined ||
       value.search.amountMinor !== undefined || value.search.amountToleranceMinor !== undefined)) {
    context.addIssue({ code: 'custom', path: ['search'], message: 'search overrides require discovery mode' });
  }
  if (value.search.startDate && value.search.endDate && value.search.startDate > value.search.endDate) {
    context.addIssue({ code: 'custom', path: ['search'], message: 'startDate must not be after endDate' });
  }
}

function createBillMatchRequestSchema() {
  return z.strictObject(billMatchRequestFieldsV3);
}

export const billMatchRequestSchemaV3 = createBillMatchRequestSchema().superRefine(refineBillMatchRequestV3);

export const billMatchResponseSchemaV3 = z.strictObject({
  contractVersion: z.literal('3.0'),
  requestRef: sourceReferenceSchema,
  billRef: sourceReferenceSchema,
  disposition: z.enum(['noCandidates', 'belowThreshold', 'ambiguous', 'suggested']),
  advisoryTransactionRef: sourceReferenceSchema.nullable(),
  candidates: z.array(billMatchCandidateSchemaV2.extend({
    rank: z.number().int().min(1).max(50),
    payeeRef: payeeRefSchema.nullable(),
    reviewedPayeeMatch: z.boolean(),
  })).max(50),
  searchContext: billMatchSearchContextSchemaV2.extend({
    mode: z.enum(['check', 'discovery']),
    searchAmountMinor: z.number().int().safe().positive().max(100_000_000_000),
    searchAmountToleranceMinor: z.number().int().safe().nonnegative().max(2_000_000_000),
    scoringAmountMinor: z.number().int().safe().positive().max(100_000_000_000),
    resultLimit: z.number().int().min(1).max(50),
    resultsTruncated: z.boolean(),
  }),
});

export type BillMatchRequestV3 = z.infer<typeof billMatchRequestSchemaV3>;
export type BillMatchResponseV3 = z.infer<typeof billMatchResponseSchemaV3>;

export function parseBillMatchRequestV3(value: unknown): BillMatchRequestV3 {
  return parseContractV1(billMatchRequestSchemaV3, value, 'bill match request v3');
}

export function parseBillMatchResponseV3(value: unknown): BillMatchResponseV3 {
  return parseContractV1(billMatchResponseSchemaV3, value, 'bill match response v3');
}
