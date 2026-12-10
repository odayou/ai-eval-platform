import React, { useCallback, useEffect, useState } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import {
  Button,
  Descriptions,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from 'antd';
import {
  ArrowLeftOutlined,
  CheckCircleOutlined,
  EditOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
  RollbackOutlined,
  SaveOutlined,
  ThunderboltOutlined,
} from '@ant-design/icons';

import * as api from '../services/api';
import type { CampaignDetail, OptimizationIteration } from '../types';

const { Title, Paragraph, Text } = Typography;
const { Option } = Select;
const { TextArea } = Input;

const statusColor: Record<string, string> = {
  CREATED: 'default',
  EVALUATING: 'processing',
  GATE_CHECKING: 'processing',
  ACCEPTED: 'blue',
  PUBLISHED: 'success',
  REJECTED: 'error',
  ROLLED_BACK: 'warning',
  BUDGET_EXHAUSTED: 'warning',
};

const iterationStatusColor: Record<string, string> = {
  PENDING: 'default',
  ANALYZED: 'blue',
  PATCH_READY: 'blue',
  EVAL_RUNNING: 'processing',
  EVAL_COMPLETED: 'blue',
  GATE_PASSED: 'success',
  GATE_FAILED: 'error',
  DISCARDED: 'default',
};

const GateCell: React.FC<{ gate?: Record<string, any> | null }> = ({ gate }) => {
  if (!gate) return <Text type="secondary">待判定</Text>;
  return (
    <Tag color={gate.passed ? 'success' : 'error'}>{gate.passed ? '通过' : '未通过'}</Tag>
  );
};

const textOf = (value: any): string => {
  if (value === null || value === undefined || value === '') return '-';
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
};

const annotationStatusColor: Record<string, string> = {
  pending: 'default',
  candidate: 'blue',
  confirmed: 'success',
  rejected: 'error',
};

const OptimizationDetailPage: React.FC = () => {
  const { id } = useParams<{ id: string }>();
  const campaignId = Number(id);
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const [form] = Form.useForm();
  const [annotationForm] = Form.useForm();
  const [detail, setDetail] = useState<CampaignDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [selectedIteration, setSelectedIteration] = useState<OptimizationIteration | null>(null);
  const [patchModalOpen, setPatchModalOpen] = useState(false);
  const [rollbackModalOpen, setRollbackModalOpen] = useState(false);
  const [rollbackVersionId, setRollbackVersionId] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [activeTab, setActiveTab] = useState(searchParams.get('tab') || 'overview');
  const [annotationRows, setAnnotationRows] = useState<any[]>([]);
  const [annotationLoading, setAnnotationLoading] = useState(false);
  const [annotationPage, setAnnotationPage] = useState(1);
  const [annotationPageSize, setAnnotationPageSize] = useState(10);
  const [annotationTotal, setAnnotationTotal] = useState(0);
  const [annotationStatusFilter, setAnnotationStatusFilter] = useState<'all' | 'pending' | 'confirmed' | 'rejected'>('all');
  const [annotationModalRow, setAnnotationModalRow] = useState<any | null>(null);

  const loadDetail = useCallback(async () => {
    if (!campaignId) return;
    setLoading(true);
    try {
      const data: CampaignDetail = await api.getOptimizationCampaign(campaignId);
      setDetail(data);
      setSelectedIteration((current) => {
        if (!data.iterations.length) return null;
        const found = data.iterations.find((item) => item.id === current?.id);
        return found || data.iterations[data.iterations.length - 1];
      });
    } catch (error: any) {
      message.error(error?.response?.data?.detail || '加载优化任务失败');
    } finally {
      setLoading(false);
    }
  }, [campaignId]);

  useEffect(() => {
    loadDetail();
  }, [loadDetail]);

  const hasRunning = detail?.iterations.some(
    (item) =>
      item.status === 'EVAL_RUNNING' ||
      item.eval_task_status === 'running' ||
      item.eval_task_status === 'pending' ||
      item.validation_task_status === 'running' ||
      item.validation_task_status === 'pending' ||
      item.holdout_task_status === 'running' ||
      item.holdout_task_status === 'pending',
  );

  useEffect(() => {
    if (!hasRunning && !detail?.campaign.auto_loop_enabled) return;
    const timer = window.setInterval(loadDetail, 2000);
    return () => window.clearInterval(timer);
  }, [hasRunning, detail?.campaign.auto_loop_enabled, loadDetail]);

  const runAction = async (action: () => Promise<any>, successText: string) => {
    setBusy(true);
    try {
      await action();
      message.success(successText);
      await loadDetail();
    } catch (error: any) {
      message.error(error?.response?.data?.detail || '操作失败');
    } finally {
      setBusy(false);
    }
  };

  const loadAnnotationRows = async () => {
    if (!detail || !selectedIteration) {
      setAnnotationRows([]);
      return;
    }
    setAnnotationLoading(true);
    try {
      const data = await api.getReportRows(
        detail.campaign.dev_baseline_eval_id,
        annotationPage,
        annotationPageSize,
      );
      setAnnotationTotal(data.total || 0);
      const candidates = selectedIteration.annotation_candidates_json || [];
      const confirmed = selectedIteration.confirmed_annotations_json || [];
      const persisted = detail.annotations || [];
      const byRow = (items: any[], rowId: number) =>
        items.find((item: any) => Number(item.row_id) === Number(rowId));
      const persistedByRow = (rowId: number) =>
        persisted.find((item: any) => Number(item.dataset_row_id) === Number(rowId));

      const merged = (data.items || []).map((row: any) => {
        const snapshot = row.input_snapshot || {};
        const trace = row.endpoint_trace || {};
        const extracted = trace.extracted_fields || {};
        const persistedItem = persistedByRow(row.dataset_row_id);
        const jsonCandidate = byRow(candidates, row.dataset_row_id) || {};
        const candidate = persistedItem || jsonCandidate;
        const confirmedItem = byRow(confirmed, row.dataset_row_id);
        const status = confirmedItem?.status || persistedItem?.status || candidate.status || (candidate.row_id ? 'candidate' : 'pending');
        return {
          ...row,
          input_text: textOf(snapshot.user_input ?? snapshot.question ?? snapshot.input),
          response_text: textOf(extracted.response ?? snapshot.response),
          reference_text: textOf(snapshot.reference ?? snapshot.expected_answer),
          annotation: {
            row_id: row.dataset_row_id,
            expected_answer: persistedItem?.expected_answer ?? candidate.expected_answer ?? snapshot.reference ?? '',
            rationale: persistedItem?.rationale ?? candidate.rationale ?? '',
            status,
            source: persistedItem?.source || candidate.source || (candidate.row_id ? 'model' : 'human'),
            confidence: persistedItem?.confidence ?? candidate.confidence ?? null,
            thinker_expected_answer: jsonCandidate.expected_answer ?? '',
            thinker_rationale: jsonCandidate.rationale ?? '',
          },
        };
      });

      const filtered = annotationStatusFilter === 'all'
        ? merged
        : merged.filter((row: any) => row.annotation.status === annotationStatusFilter);
      setAnnotationRows(filtered);
    } catch (error: any) {
      message.error(error?.response?.data?.detail || '加载标注明细失败');
    } finally {
      setAnnotationLoading(false);
    }
  };

  useEffect(() => {
    if (activeTab === 'annotations') {
      loadAnnotationRows();
    }
  }, [detail, selectedIteration, activeTab, annotationStatusFilter, annotationPage, annotationPageSize]);

  const saveAnnotationItems = async (items: any[], successText: string) => {
    if (!selectedIteration || !items.length) return;
    await runAction(
      () => api.saveOptimizationAnnotations(campaignId, {
        iteration_id: selectedIteration.id,
        items,
      }),
      successText,
    );
  };

  const openAnnotationModal = (row: any) => {
    setAnnotationModalRow(row);
    annotationForm.setFieldsValue({
      expected_answer: row.annotation.expected_answer || '',
      rationale: row.annotation.rationale || '',
      status: row.annotation.status === 'pending' ? 'candidate' : row.annotation.status || 'candidate',
      confidence: row.annotation.confidence ?? undefined,
    });
  };

  const submitAnnotationModal = async () => {
    if (!annotationModalRow) return;
    let values: any;
    try {
      values = await annotationForm.validateFields();
    } catch {
      return;
    }
    const item = {
      ...annotationModalRow.annotation,
      ...values,
      confidence: values.confidence ?? null,
      source: 'human',
    };
    await saveAnnotationItems([item], '标注已保存');
    setAnnotationModalRow(null);
    annotationForm.resetFields();
  };

  const handleThinkerIterate = () =>
    runAction(
      () => api.iterateOptimizationCampaign(campaignId, { use_thinker: true }),
      '已创建迭代并启动 dev 评测',
    );

  const handleManualPatch = async () => {
    let values: any;
    try {
      values = await form.validateFields();
    } catch {
      return;
    }
    const parse = (text: string | undefined, fallback: any) => {
      if (!text || !text.trim()) return fallback;
      return JSON.parse(text);
    };
    let payload: any;
    try {
      payload = {
        use_thinker: false,
        diagnosis_json: parse(values.diagnosis_json, undefined),
        hypothesis_json: parse(values.hypothesis_json, undefined),
        annotation_candidates_json: parse(values.annotation_candidates_json, undefined),
        prompt_patch_json: parse(values.prompt_patch_json, undefined),
        note: values.note,
      };
    } catch {
      message.error('JSON 格式不正确，请检查补丁字段');
      return;
    }
    await runAction(() => api.acceptPromptPatch(campaignId, payload), '手工补丁已提交，评测已启动');
    setPatchModalOpen(false);
    form.resetFields();
  };

  const iterationColumns = [
    {
      title: '轮次',
      dataIndex: 'iteration_no',
      key: 'iteration_no',
      render: (value: number) => `#${value}`,
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      render: (value: string) => (
        <Tag color={iterationStatusColor[value] || 'default'}>{value}</Tag>
      ),
    },
    {
      title: '评测',
      key: 'eval',
      render: (_: unknown, record: OptimizationIteration) => (
        <Space direction="vertical" size={0}>
          <Text type="secondary">dev: {record.eval_task_status || '-'}</Text>
          {record.validation_task_status && (
            <Text type="secondary">validation: {record.validation_task_status}</Text>
          )}
          {record.holdout_task_status && (
            <Text type="secondary">holdout: {record.holdout_task_status}</Text>
          )}
        </Space>
      ),
    },
    {
      title: '通过率',
      dataIndex: 'eval_task_pass_rate',
      key: 'eval_task_pass_rate',
      render: (value: number | null) =>
        value === null || value === undefined ? '-' : `${(value * 100).toFixed(1)}%`,
    },
    {
      title: '门禁',
      key: 'gate',
      render: (_: unknown, record: OptimizationIteration) => (
        <GateCell gate={record.gate_result_json} />
      ),
    },
    {
      title: '决策',
      dataIndex: 'decision',
      key: 'decision',
      render: (value: string | null) => value || '-',
    },
    {
      title: '操作',
      key: 'actions',
      render: (_: unknown, record: OptimizationIteration) => (
        <Button type="link" onClick={() => setSelectedIteration(record)}>
          查看
        </Button>
      ),
    },
  ];

  if (!detail) {
    return (
      <div className="page-container">
        <Button icon={<ArrowLeftOutlined />} onClick={() => navigate('/optimizations')}>
          返回列表
        </Button>
        <Title level={3} style={{ marginTop: 16 }}>
          加载中…
        </Title>
      </div>
    );
  }

  const { campaign, gate_policy: policy, prompt_versions: versions, iterations } = detail;
  const currentVersion = versions.find((item) => item.id === campaign.current_prompt_version_id);
  const publishedVersion = versions.find(
    (item) => item.id === campaign.published_prompt_version_id,
  );
  const pendingPublish = iterations.some(
    (item) =>
      item.decision === 'accept' &&
      campaign.published_prompt_version_id !== item.candidate_prompt_version_id,
  );

  const renderIterationDetail = (iteration: OptimizationIteration | null) => {
    if (!iteration) return <Text type="secondary">暂无迭代，请先执行一轮。</Text>;
    const gateChecks = iteration.gate_result_json?.checks || [];
    return (
      <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <Space wrap>
          <Button
            type="primary"
            icon={<ReloadOutlined />}
            loading={busy}
            onClick={() =>
              runAction(
                () => api.refreshOptimizationIteration(campaignId, iteration.id),
                '已刷新迭代状态',
              )
            }
          >
            刷新判定
          </Button>
          <Button
            icon={<CheckCircleOutlined />}
            loading={busy}
            disabled={!!iteration.decision || iteration.status !== 'GATE_PASSED'}
            onClick={() =>
              runAction(
                () =>
                  api.decideOptimizationIteration(campaignId, iteration.id, { action: 'gate' }),
                '已完成判定',
              )
            }
          >
            执行判定
          </Button>
          <Button
            type="primary"
            loading={busy}
            disabled={iteration.decision !== 'accept' && iteration.decision !== 'publish'}
            onClick={() =>
              runAction(() => api.publishOptimizationCampaign(campaignId, { iteration_id: iteration.id }), '提示词已发布')
            }
          >
            发布该版本
          </Button>
          <Button
            danger
            loading={busy}
            disabled={!iteration.annotation_candidates_json?.length}
            onClick={() =>
              runAction(
                () =>
                  api.confirmOptimizationAnnotations(campaignId, {
                    iteration_id: iteration.id,
                    row_ids: (iteration.annotation_candidates_json || []).map(
                      (item: any) => item.row_id,
                    ),
                  }),
                '标注建议已确认（不写回数据集）',
              )
            }
          >
            确认全部标注建议
          </Button>
        </Space>

        <Descriptions bordered size="small" column={2}>
          <Descriptions.Item label="迭代">{iteration.iteration_no}</Descriptions.Item>
          <Descriptions.Item label="状态">{iteration.status}</Descriptions.Item>
          <Descriptions.Item label="Dev 评测任务">{iteration.eval_task_id || '-'}</Descriptions.Item>
          <Descriptions.Item label="Holdout 评测任务">
            {iteration.holdout_eval_task_id || '-'}
          </Descriptions.Item>
          <Descriptions.Item label="门禁">
            <GateCell gate={iteration.gate_result_json} />
          </Descriptions.Item>
          <Descriptions.Item label="决策">{iteration.decision || '-'}</Descriptions.Item>
          <Descriptions.Item label="决策原因" span={2}>
            {iteration.decision_reason || '-'}
          </Descriptions.Item>
        </Descriptions>

        {gateChecks.length > 0 && (
          <Table
            size="small"
            rowKey="name"
            pagination={false}
            dataSource={gateChecks}
            columns={[
              { title: '门禁项', dataIndex: 'name', key: 'name' },
              {
                title: '结果',
                dataIndex: 'passed',
                key: 'passed',
                render: (value: boolean) => (
                  <Tag color={value ? 'success' : 'error'}>{value ? '通过' : '未通过'}</Tag>
                ),
              },
              { title: '说明', dataIndex: 'detail', key: 'detail' },
            ]}
          />
        )}

        <div>
          <Text strong>失败分析</Text>
          <pre style={{ background: '#fafafa', padding: 12, overflow: 'auto', maxHeight: 220 }}>
            {JSON.stringify(iteration.diagnosis_json || {}, null, 2)}
          </pre>
        </div>
        <div>
          <Text strong>假设</Text>
          <pre style={{ background: '#fafafa', padding: 12, overflow: 'auto', maxHeight: 220 }}>
            {JSON.stringify(iteration.hypothesis_json || {}, null, 2)}
          </pre>
        </div>
        <div>
          <Text strong>反思记录</Text>
          <pre style={{ background: '#fafafa', padding: 12, overflow: 'auto', maxHeight: 220 }}>
            {JSON.stringify(iteration.reflection_json || {}, null, 2)}
          </pre>
        </div>
      </Space>
    );
  };

  const renderAnnotationWorkbench = () => {
    if (!selectedIteration) {
      return <Text type="secondary">请先执行一轮迭代，再在这里人工标注。</Text>;
    }

    const adoptThinker = async () => {
      const items = annotationRows
        .filter((row: any) => row.annotation.thinker_expected_answer)
        .map((row: any) => ({
          ...row.annotation,
          expected_answer: row.annotation.thinker_expected_answer,
          rationale: row.annotation.thinker_rationale,
          status: 'confirmed',
          source: 'model',
          confidence: row.annotation.confidence ?? 0.8,
        }));
      await saveAnnotationItems(items, `已采纳 ${items.length} 条 Thinker 建议`);
    };

    const confirmVisible = async () => {
      const items = annotationRows
        .filter((row: any) => row.annotation.expected_answer)
        .map((row: any) => ({
          ...row.annotation,
          status: 'confirmed',
          source: 'human',
        }));
      await saveAnnotationItems(items, `已确认 ${items.length} 条标注`);
    };

    const rejectVisible = async () => {
      const items = annotationRows.map((row: any) => ({
        ...row.annotation,
        status: 'rejected',
        source: 'human',
      }));
      await saveAnnotationItems(items, `已驳回 ${items.length} 条标注`);
    };

    const saveVisible = async () => {
      const items = annotationRows.map((row: any) => ({
        ...row.annotation,
        source: 'human',
      }));
      await saveAnnotationItems(items, `已保存 ${items.length} 条标注`);
    };

    const columns = [
      {
        title: '行',
        key: 'row',
        width: 110,
        render: (_: unknown, row: any) => (
          <Space direction="vertical" size={0}>
            <Text strong>#{row.dataset_row_id}</Text>
            <Text type="secondary">序号 {row.row_index}</Text>
          </Space>
        ),
      },
      {
        title: '输入',
        key: 'input',
        width: 220,
        render: (_: unknown, row: any) => (
          <div style={{ maxHeight: 90, overflow: 'auto', whiteSpace: 'pre-wrap' }}>{row.input_text}</div>
        ),
      },
      {
        title: '模型输出',
        key: 'response',
        width: 220,
        render: (_: unknown, row: any) => (
          <div style={{ maxHeight: 90, overflow: 'auto', whiteSpace: 'pre-wrap' }}>{row.response_text}</div>
        ),
      },
      {
        title: '参考',
        key: 'reference',
        width: 180,
        render: (_: unknown, row: any) => (
          <div style={{ maxHeight: 90, overflow: 'auto', whiteSpace: 'pre-wrap' }}>{row.reference_text}</div>
        ),
      },
      {
        title: '评测结果',
        key: 'result',
        width: 100,
        render: (_: unknown, row: any) => {
          if (row.error) return <Tag color="error">错误</Tag>;
          return row.is_pass ? <Tag color="success">通过</Tag> : <Tag color="error">失败</Tag>;
        },
      },
      {
        title: 'Thinker 建议',
        key: 'thinker',
        width: 220,
        render: (_: unknown, row: any) => (
          <Space direction="vertical" size={0}>
            <Text type="secondary">答案：{row.annotation.thinker_expected_answer || '-'}</Text>
            <Text type="secondary">依据：{row.annotation.thinker_rationale || '-'}</Text>
          </Space>
        ),
      },
      {
        title: '人工标注',
        key: 'human',
        width: 220,
        render: (_: unknown, row: any) => (
          <Space direction="vertical" size={0}>
            <Text>答案：{row.annotation.expected_answer || '-'}</Text>
            <Text type="secondary">依据：{row.annotation.rationale || '-'}</Text>
          </Space>
        ),
      },
      {
        title: '状态',
        key: 'status',
        width: 100,
        render: (_: unknown, row: any) => (
          <Tag color={annotationStatusColor[row.annotation.status] || 'default'}>
            {row.annotation.status}
          </Tag>
        ),
      },
      {
        title: '操作',
        key: 'actions',
        width: 180,
        render: (_: unknown, row: any) => (
          <Space size={0} direction="vertical">
            <Button type="link" size="small" icon={<EditOutlined />} onClick={() => openAnnotationModal(row)}>
              编辑
            </Button>
            <Button
              type="link"
              size="small"
              disabled={!row.annotation.thinker_expected_answer}
              onClick={() => saveAnnotationItems([{
                ...row.annotation,
                expected_answer: row.annotation.thinker_expected_answer,
                rationale: row.annotation.thinker_rationale,
                status: 'confirmed',
                source: 'model',
              }], '已采纳该条建议')}
            >
              采纳建议
            </Button>
          </Space>
        ),
      },
    ];

    return (
      <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <Text type="secondary">
          只展示本任务 dev baseline 的明细；holdout 失败明细与答案不会进入这里，也不会进入 Thinker。
        </Text>
        <Space wrap>
          <Select
            style={{ width: 180 }}
            value={annotationStatusFilter}
            onChange={(value) => {
              setAnnotationStatusFilter(value);
              setAnnotationPage(1);
            }}
            options={[
              { label: '全部状态', value: 'all' },
              { label: '未标注', value: 'pending' },
              { label: '候选', value: 'candidate' },
              { label: '已确认', value: 'confirmed' },
              { label: '已驳回', value: 'rejected' },
            ]}
          />
          <Button icon={<CheckCircleOutlined />} onClick={adoptThinker} disabled={busy}>
            采纳本页 Thinker 建议
          </Button>
          <Button type="primary" icon={<SaveOutlined />} onClick={saveVisible} disabled={busy}>
            保存本页标注
          </Button>
          <Button onClick={confirmVisible} disabled={busy}>
            确认本页标注
          </Button>
          <Button danger onClick={rejectVisible} disabled={busy}>
            驳回本页标注
          </Button>
        </Space>
        {detail.annotation_versions.length > 0 && (
          <div>
            <Text strong>标注版本：</Text>{' '}
            <Space wrap size={[6, 6]}>
              {detail.annotation_versions.map((version) => (
                <Tag key={version.id} color="blue">
                  {version.version} · {version.annotation_count} 条
                </Tag>
              ))}
            </Space>
          </div>
        )}
        <Table
          rowKey="dataset_row_id"
          size="small"
          columns={columns}
          dataSource={annotationRows}
          loading={annotationLoading}
          pagination={{
            current: annotationPage,
            pageSize: annotationPageSize,
            total: annotationTotal,
            showSizeChanger: true,
            showTotal: (total) => `共 ${total} 条`,
            onChange: (page, pageSize) => {
              setAnnotationPage(page);
              setAnnotationPageSize(pageSize);
            },
          }}
          scroll={{ x: 1500 }}
        />
      </Space>
    );
  };

  const tabItems = [
    {
      key: 'overview',
      label: '任务概览',
      children: (
        <Space direction="vertical" size="middle" style={{ width: '100%' }}>
          <Descriptions bordered size="small" column={2}>
            <Descriptions.Item label="状态">
              <Tag color={statusColor[campaign.status] || 'default'}>{campaign.status}</Tag>
            </Descriptions.Item>
            <Descriptions.Item label="轮次">
              {campaign.current_iteration} / {campaign.max_iterations}
            </Descriptions.Item>
            <Descriptions.Item label="被测接口 ID">{campaign.subject_endpoint_id}</Descriptions.Item>
            <Descriptions.Item label="Thinker LLM ID">
              {campaign.thinker_llm_config_id || '-'}
            </Descriptions.Item>
            <Descriptions.Item label="Dev baseline">#{campaign.dev_baseline_eval_id}</Descriptions.Item>
            <Descriptions.Item label="Holdout baseline">
              {campaign.holdout_baseline_eval_id ? `#${campaign.holdout_baseline_eval_id}` : '未配置'}
            </Descriptions.Item>
            <Descriptions.Item label="当前提示词">
              {currentVersion ? `${currentVersion.name} (#${currentVersion.id})` : '-'}
            </Descriptions.Item>
            <Descriptions.Item label="生产提示词">
              {publishedVersion ? `${publishedVersion.name} (#${publishedVersion.id})` : '未发布'}
            </Descriptions.Item>
            <Descriptions.Item label="auto_publish">
              <Tag color={policy.auto_publish ? 'warning' : 'success'}>
                {String(policy.auto_publish)}
              </Tag>
            </Descriptions.Item>
            <Descriptions.Item label="门禁策略">{policy.name}</Descriptions.Item>
            <Descriptions.Item label="Thinker 预算">
              {campaign.thinker_token_count ?? 0} / {campaign.thinker_token_budget ?? 200000} token
              （{campaign.thinker_call_count ?? 0} 次调用）
            </Descriptions.Item>
            <Descriptions.Item label="发布历史" span={2}>
              {campaign.publish_history?.length || 0} 条
            </Descriptions.Item>
          </Descriptions>
          <Space wrap>
            <Button
              type="primary"
              icon={<ThunderboltOutlined />}
              loading={busy}
              onClick={handleThinkerIterate}
              disabled={campaign.status === 'PUBLISHED' || pendingPublish}
            >
              执行 Thinker 迭代
            </Button>
            <Button
              onClick={() => setPatchModalOpen(true)}
              disabled={campaign.status === 'PUBLISHED' || pendingPublish}
            >
              手工提交补丁
            </Button>
            <Button icon={<RollbackOutlined />} onClick={() => setRollbackModalOpen(true)}>
              回滚版本
            </Button>
            <Button
              icon={<PlayCircleOutlined />}
              loading={busy}
              disabled={
                !!campaign.auto_loop_enabled ||
                campaign.status === 'PUBLISHED' ||
                campaign.status === 'BUDGET_EXHAUSTED'
              }
              onClick={() => runAction(() => api.startOptimizationAutoLoop(campaignId), '自动多轮已启动')}
            >
              启动自动多轮
            </Button>
            <Button
              icon={<PauseCircleOutlined />}
              loading={busy}
              disabled={!campaign.auto_loop_enabled}
              onClick={() => runAction(() => api.stopOptimizationAutoLoop(campaignId), '自动多轮已停止')}
            >
              停止自动多轮
            </Button>
          </Space>
          {campaign.auto_loop_enabled && (
            <Text type="secondary">自动循环中：分析、改写、复测、门禁失败后自动进入下一轮；门禁通过会停下等待人工发布。</Text>
          )}
          {pendingPublish && (
            <Text type="warning">有已接受但未发布的迭代，请先发布或回滚后再继续。</Text>
          )}
        </Space>
      ),
    },
    {
      key: 'iterations',
      label: '迭代记录',
      children: (
        <Space direction="vertical" size="large" style={{ width: '100%' }}>
          <Table
            rowKey="id"
            size="small"
            columns={iterationColumns}
            dataSource={iterations}
            loading={loading}
            pagination={false}
          />
          {renderIterationDetail(selectedIteration)}
        </Space>
      ),
    },
    {
      key: 'annotations',
      label: '标注工作台',
      children: renderAnnotationWorkbench(),
    },
    {
      key: 'diff',
      label: '提示词对比',
      children: (
        <div style={{ display: 'flex', gap: 16 }}>
          <div style={{ flex: 1 }}>
            <Text strong>本轮基线提示词</Text>
            <pre style={{ background: '#fafafa', padding: 12, minHeight: 320, overflow: 'auto' }}>
              {selectedIteration?.base_prompt_content || currentVersion?.content || ''}
            </pre>
          </div>
          <div style={{ flex: 1 }}>
            <Text strong>本轮候选提示词</Text>
            <pre style={{ background: '#f6ffed', padding: 12, minHeight: 320, overflow: 'auto' }}>
              {selectedIteration?.candidate_prompt_content || ''}
            </pre>
          </div>
        </div>
      ),
    },
    {
      key: 'history',
      label: '发布 / 回滚',
      children: (
        <Table
          rowKey={(_, index) => String(index)}
          size="small"
          pagination={false}
          dataSource={campaign.publish_history || []}
          columns={[
            { title: '动作', dataIndex: 'action', key: 'action' },
            {
              title: '从版本',
              dataIndex: 'from_prompt_version_id',
              key: 'from_prompt_version_id',
              render: (value: number | null) => value || '-',
            },
            { title: '到版本', dataIndex: 'to_prompt_version_id', key: 'to_prompt_version_id' },
            { title: '原因', dataIndex: 'reason', key: 'reason' },
            { title: '时间', dataIndex: 'at', key: 'at' },
          ]}
          locale={{ emptyText: '暂无发布或回滚记录' }}
        />
      ),
    },
    {
      key: 'audit',
      label: '审计记录',
      children: (
        <Table
          rowKey="id"
          size="small"
          pagination={{ pageSize: 20, showSizeChanger: true }}
          dataSource={detail.audit_logs}
          columns={[
            {
              title: '时间',
              dataIndex: 'created_at',
              key: 'created_at',
              render: (value: string) => (value ? new Date(value).toLocaleString() : '-'),
            },
            { title: '动作', dataIndex: 'action', key: 'action' },
            {
              title: '资源',
              key: 'resource',
              render: (_: unknown, row: any) => `${row.resource_type} #${row.resource_id || '-'}`,
            },
            { title: '输入摘要', dataIndex: 'input_digest', key: 'input_digest' },
            {
              title: '结果',
              dataIndex: 'result_ref',
              key: 'result_ref',
              render: (value: string | null) => (
                <div style={{ maxWidth: 420, maxHeight: 80, overflow: 'auto', whiteSpace: 'pre-wrap' }}>
                  {value || '-'}
                </div>
              ),
            },
          ]}
          locale={{ emptyText: '暂无审计记录' }}
        />
      ),
    },
  ];

  return (
    <div className="page-container">
      <Space direction="vertical" size="large" style={{ width: '100%' }}>
        <div>
          <Button icon={<ArrowLeftOutlined />} onClick={() => navigate('/optimizations')}>
            返回列表
          </Button>
          <Title level={3} style={{ marginTop: 12, marginBottom: 4 }}>
            {campaign.name}
          </Title>
          <Paragraph type="secondary">{campaign.description || '暂无描述'}</Paragraph>
        </div>

        <Tabs
          activeKey={activeTab}
          onChange={(key) => {
            setActiveTab(key);
            setSearchParams({ tab: key });
          }}
          items={tabItems}
        />
      </Space>

      <Modal
        title="手工提交提示词补丁"
        open={patchModalOpen}
        onCancel={() => setPatchModalOpen(false)}
        onOk={handleManualPatch}
        okText="提交并评测"
        cancelText="取消"
        confirmLoading={busy}
        width={760}
        destroyOnClose
      >
        <Form form={form} layout="vertical" preserve={false}>
          <Form.Item name="note" label="变更说明">
            <Input />
          </Form.Item>
          <Form.Item
            name="prompt_patch_json"
            label="Prompt Patch（JSON）"
            rules={[{ required: true, message: '请填写 prompt_patch' }]}
            extra='{"type":"replace_text","old_text":"原文片段","new_text":"新文本"} 或 {"type":"full_rewrite","new_text":"完整提示词"}'
          >
            <TextArea rows={7} />
          </Form.Item>
          <Form.Item name="hypothesis_json" label="假设（JSON，可选）">
            <TextArea rows={4} />
          </Form.Item>
          <Form.Item name="diagnosis_json" label="失败分析（JSON，可选）">
            <TextArea rows={4} />
          </Form.Item>
          <Form.Item name="annotation_candidates_json" label="标注建议（JSON 数组，可选）">
            <TextArea rows={4} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={`标注数据行 #${annotationModalRow?.dataset_row_id ?? '-'}`}
        open={!!annotationModalRow}
        onCancel={() => setAnnotationModalRow(null)}
        onOk={submitAnnotationModal}
        okText="保存"
        cancelText="取消"
        confirmLoading={busy}
        width={720}
        destroyOnClose
      >
        <Form form={annotationForm} layout="vertical" preserve={false}>
          <Form.Item label="输入">
            <div style={{ whiteSpace: 'pre-wrap', maxHeight: 120, overflow: 'auto', background: '#fafafa', padding: 8 }}>
              {annotationModalRow?.input_text || '-'}
            </div>
          </Form.Item>
          <Form.Item label="模型输出">
            <div style={{ whiteSpace: 'pre-wrap', maxHeight: 120, overflow: 'auto', background: '#fafafa', padding: 8 }}>
              {annotationModalRow?.response_text || '-'}
            </div>
          </Form.Item>
          <Form.Item name="expected_answer" label="正确答案" rules={[{ required: true, message: '请填写正确答案' }]}>
            <TextArea rows={4} placeholder="这题正确答案应该是什么" />
          </Form.Item>
          <Form.Item name="rationale" label="判断依据" rules={[{ required: true, message: '请填写判断依据' }]}>
            <TextArea rows={4} placeholder="为什么这个答案是正确的" />
          </Form.Item>
          <Form.Item name="status" label="状态">
            <Select
              options={[
                { label: '候选', value: 'candidate' },
                { label: '已确认', value: 'confirmed' },
                { label: '已驳回', value: 'rejected' },
              ]}
            />
          </Form.Item>
          <Form.Item name="confidence" label="置信度（0 ~ 1）">
            <InputNumber min={0} max={1} step={0.05} style={{ width: '100%' }} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="回滚已发布提示词"
        open={rollbackModalOpen}
        onCancel={() => setRollbackModalOpen(false)}
        onOk={() =>
          runAction(
            () =>
              api.rollbackOptimizationCampaign(campaignId, {
                prompt_version_id: rollbackVersionId,
              }),
            '已回滚',
          ).then(() => setRollbackModalOpen(false))
        }
        okText="回滚"
        cancelText="取消"
        confirmLoading={busy}
      >
        <Select
          style={{ width: '100%' }}
          placeholder="选择已发布版本（留空则自动回滚到上一版本）"
          allowClear
          value={rollbackVersionId}
          onChange={setRollbackVersionId}
        >
          {versions
            .filter((item) => item.status === 'published')
            .map((item) => (
              <Option key={item.id} value={item.id}>
                {item.name} (#{item.id})
              </Option>
            ))}
        </Select>
      </Modal>
    </div>
  );
};

export default OptimizationDetailPage;
