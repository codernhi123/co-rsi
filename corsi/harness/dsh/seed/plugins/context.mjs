// Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
export const name = 'corsi-candidate-context'
export const inject = ['systemPrompt']

export function apply(ctx) {
  ctx.systemPrompt.section({
    name: 'corsi-candidate-context',
    order: 200,
    text: 'CO-RSI candidate plugin is active.',
    interpolate: false,
  })
}
