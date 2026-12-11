/** A privacy limitation is independent of whether execution finished. */
export function RunOutputPrivacyNotice({ visible }: { visible?: boolean }) {
  if (!visible) return null
  return (
    <p role="status" data-testid="tool-output-privacy-notice">
      部分工具结果已按隐私规则脱敏，结果可能不完整。
    </p>
  )
}
