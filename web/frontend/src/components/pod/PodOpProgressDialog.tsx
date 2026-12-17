import { RenameProgressDialog } from '@/components/pod/RenameProgressDialog'

/**
 * Progress dialog for the background delete / restart jobs. Thin wrapper over
 * {@link RenameProgressDialog} (the stream shape is identical) so every call
 * site doesn't repeat the wording. The job's `result` event carries `name`, so
 * `onDone` receives the pod name just like rename/migrate.
 */
export function PodOpProgressDialog({
  kind, open, onClose, jobId, podName, onDone,
}: {
  kind: 'delete' | 'restart'
  open: boolean
  onClose: () => void
  jobId: string | null
  podName: string
  onDone: (name: string) => void
}) {
  const isDelete = kind === 'delete'
  return (
    <RenameProgressDialog
      open={open}
      onClose={onClose}
      jobId={jobId}
      podName={podName}
      onDone={onDone}
      title={isDelete ? '正在删除' : '正在重启'}
      description={isDelete
        ? `${podName} 正在删除（环境内数据将丢失）`
        : `${podName} 正在重启`}
      streamBase="/api/pods/op-jobs"
      doneText={isDelete ? '已删除' : '已重启'}
      doneLabel={isDelete ? '关闭' : '完成'}
      failPrefix={isDelete ? '删除失败' : '重启失败'}
      runningHint={isDelete
        ? '删除在后台进行，请勿关闭页面'
        : '重启在后台进行，这个窗口会显示做到哪一步'}
      autoAdvance={false}
      submittingText={isDelete ? '正在提交删除请求…' : '正在提交重启请求…'}
    />
  )
}
