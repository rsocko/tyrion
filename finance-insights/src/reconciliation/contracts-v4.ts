import { z } from 'zod';
import { parseContractV1, sourceReferenceSchema } from '../contracts/primitives.js';
import { payeeRefSchema } from '../contracts/payee-patterns-v1.js';
import { billMatchCandidateSchemaV2, billMatchSearchContextSchemaV2 } from './contracts-v2.js';
import { billMatchRequestFieldsV3, refineBillMatchRequestV3 } from './contracts-v3.js';

export const billMatchRequestSchemaV4 = z.strictObject({
  ...billMatchRequestFieldsV3,
  contractVersion: z.literal('4.0'),
}).superRefine(refineBillMatchRequestV3);

export const billMatchResponseSchemaV4 = z.strictObject({
  contractVersion: z.literal('4.0'),
  requestRef: sourceReferenceSchema,
  billRef: sourceReferenceSchema,
  disposition: z.enum(['noCandidates', 'belowThreshold', 'ambiguous', 'suggested']),
  advisoryTransactionRef: sourceReferenceSchema.nullable(),
  candidates: z.array(billMatchCandidateSchemaV2.extend({
    rank: z.number().int().min(1).max(50),
    payeeRef: payeeRefSchema.nullable(),
    reviewedPayeeMatch: z.boolean(),
    checkNumberIndicator: z.string().regex(/^[0-9]{1,12}$/).nullable(),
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

export type BillMatchRequestV4 = z.infer<typeof billMatchRequestSchemaV4>;
export type BillMatchResponseV4 = z.infer<typeof billMatchResponseSchemaV4>;

export function parseBillMatchRequestV4(value: unknown): BillMatchRequestV4 {
  return parseContractV1(billMatchRequestSchemaV4, value, 'bill match request v4');
}

export function parseBillMatchResponseV4(value: unknown): BillMatchResponseV4 {
  return parseContractV1(billMatchResponseSchemaV4, value, 'bill match response v4');
}
