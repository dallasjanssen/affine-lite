import { z } from 'zod';

export function toToolJsonSchema(schema: unknown): Record<string, unknown> {
  if (!(schema instanceof z.ZodType)) {
    if (schema && typeof schema === 'object' && !Array.isArray(schema)) {
      return schema as Record<string, unknown>;
    }
    return { type: 'object', properties: {} };
  }

  const jsonSchema = z.toJSONSchema(schema, {
    target: 'draft-7',
    io: 'input',
    unrepresentable: 'any',
    override: ({ zodSchema, jsonSchema }) => {
      const { def } = zodSchema._zod;
      // Providers with strict structured output need closed objects
      if (def.type === 'object' && !def.catchall) {
        jsonSchema.additionalProperties = false;
      }
      // Discriminated unions become `oneOf`, which OpenAI strict mode rejects
      if (jsonSchema.oneOf) {
        jsonSchema.anyOf = jsonSchema.oneOf;
        delete jsonSchema.oneOf;
      }
      // `.int()` adds the safe integer range, which some providers reject
      if (jsonSchema.type === 'integer') {
        if (jsonSchema.minimum === Number.MIN_SAFE_INTEGER) {
          delete jsonSchema.minimum;
        }
        if (jsonSchema.maximum === Number.MAX_SAFE_INTEGER) {
          delete jsonSchema.maximum;
        }
      }
    },
  }) as Record<string, unknown>;
  delete jsonSchema.$schema;

  return jsonSchema;
}
