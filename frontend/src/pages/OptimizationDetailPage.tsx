import React, { useCallback, useEffect, useState } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import {
  Alert,
  AutoComplete,
  Button,
  Card,
  Checkbox,
  Descriptions,
  Divider,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Statistic,
  Table,
  Tabs,
  Tag,
  Tooltip,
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
import type { CampaignDetail, CostEstimate, OptimizationIteration } from '../types';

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
  const [editForm] = Form.useForm();
  const [editModalOpen, setEditModalOpen] = useState(false);
  const [editSubmitting, setEditSubmitting] = useState(false);
  const [endpoints, setEndpoints] = useState<any[]>([]);
  const [llmConfigs, setLlmConfigs] = useState<any[]>([]);
  const [policies, setPolicies] = useState<any[]>([]);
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
  const [annotationStatusFilter, setAnnotationStatusFilter] = useState<'all' | 'pending' | 'candidate' | 'confirmed' | 'rejected'>('all');
  const [annotationResultFilter, setAnnotationResultFilter] = useState<'all' | 'failed' | 'error' | 'passed'>('all');
  const [annotationAttributionFilter, setAnnotationAttributionFilter] = useState<'all' | 'execution_error' | 'deterministic' | 'judge' | 'unknown' | 'none'>('all');
  const [annotationModalRow, setAnnotationModalRow] = useState<any | null>(null);
  const [annotationReadiness, setAnnotationReadiness] = useState<any | null>(null);
  const [costEstimate, setCostEstimate] = useState<CostEstimate | null>(null);
  const [costLoading, setCostLoading] = useState(false);

  const loadCostEstimate = useCallback(async () => {
    if (!campaignId) return;
    setCostLoading(true);
    try {
      setCostEstimate(await api.getOptimizationCostEstimate(campaignId));
    } catch {
      setCostEstimate(null);
    } finally {
      setCostLoading(false);
    }
  }, [campaignId]);

  const loadDetail = useCallback(async () => {
    if (!campaignId) return;
    setLoading(true);
    try {
      const data: CampaignDetail = await api.getOptimizationCampaign(campaignId);
      setDetail(data);
      api.getOptimizationCostEstimate(campaignId)
        .then(setCostEstimate)
        .catch(() => setCostEstimate(null));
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

  useEffect(() => {
    Promise.all([api.listEndpointTargets(), api.listLLMConfigs(), api.listGatePolicies()])
      .then(([endpointData, llmData, policyData]) => {
        setEndpoints(Array.isArray(endpointData) ? endpointData : []);
        setLlmConfigs(Array.isArray(llmData) ? llmData : []);
        setPolicies(Array.isArray(policyData) ? policyData : []);
      })
      .catch(() => undefined);
  }, []);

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
    if (!detail) {
      setAnnotationRows([]);
      return;
    }
    setAnnotationLoading(true);
    try {
      // 工作台数据源：结果/归因/标注状态筛选与服务端分页同口径，total 即筛选后总数
      const data = await api.getAnnotationWorkbenchRows(campaignId, {
        iteration_id: selectedIteration?.id ?? null,
        page: annotationPage,
        page_size: annotationPageSize,
        result: annotationResultFilter,
        attribution: annotationAttributionFilter,
        annotation_status: annotationStatusFilter,
      });
      setAnnotationTotal(data.total || 0);
      // 无迭代时进入先行标注模式：仅 baseline 明细 + campaign 级标注（iteration_id 为空）
      const candidates = selectedIteration?.annotation_candidates_json || [];
      const confirmed = selectedIteration?.confirmed_annotations_json || [];
      const persisted = detail.annotations || [];
      const byRow = (items: any[], rowId: number) =>
        items.find((item: any) => Number(item.row_id) === Number(rowId));
      const persistedByRow = (rowId: number) => {
        const matches = persisted.filter(
          (item: any) => Number(item.dataset_row_id) === Number(rowId),
        );
        if (selectedIteration) {
          const iterMatch = matches.find(
            (item: any) => Number(item.iteration_id) === Number(selectedIteration.id),
          );
          if (iterMatch) return iterMatch;
        }
        return matches.find((item: any) => item.iteration_id == null) || matches[0];
      };

      const merged = (data.items || []).map((row: any) => {
        const snapshot = row.input_snapshot || {};
        const trace = row.endpoint_trace || {};
        const extracted = trace.extracted_fields || {};
        const persistedItem = persistedByRow(row.dataset_row_id);
        const jsonCandidate = byRow(candidates, row.dataset_row_id) || {};
        const candidate: any = persistedItem || jsonCandidate;
        const confirmedItem = byRow(confirmed, row.dataset_row_id);
        const status = confirmedItem?.status || persistedItem?.status || candidate.status || (candidate.row_id ? 'candidate' : 'pending');
        // 口径指纹比对：旧口径标注降级为待重新确认
        const currentFingerprint = annotationReadiness?.calibre_fingerprint;
        const stale = !!(
          persistedItem?.calibre_fingerprint &&
          currentFingerprint &&
          persistedItem.calibre_fingerprint !== currentFingerprint
        );
        return {
          ...row,
          input_text: textOf(snapshot.user_input ?? snapshot.question ?? snapshot.input),
          response_text: textOf(extracted.response ?? snapshot.response),
          reference_text: textOf(snapshot.reference ?? snapshot.expected_answer),
          attribution: row.attribution || null,
          stale,
          annotation: {
            row_id: row.dataset_row_id,
            expected_answer: persistedItem?.expected_answer ?? candidate.expected_answer ?? snapshot.reference ?? '',
            rationale: persistedItem?.rationale ?? candidate.rationale ?? '',
            segments: persistedItem?.segments ?? [],
            status,
            source: persistedItem?.source || candidate.source || (candidate.row_id ? 'model' : 'human'),
            confidence: persistedItem?.confidence ?? candidate.confidence ?? null,
            thinker_expected_answer: jsonCandidate.expected_answer ?? '',
            thinker_rationale: jsonCandidate.rationale ?? '',
          },
        };
      });

      setAnnotationRows(merged);
    } catch (error: any) {
      message.error(error?.response?.data?.detail || '加载标注明细失败');
    } finally {
      setAnnotationLoading(false);
    }
  };

  useEffect(() => {
    if (activeTab === 'annotations') {
      loadAnnotationRows();
      api.getAnnotationReadiness(campaignId)
        .then(setAnnotationReadiness)
        .catch(() => setAnnotationReadiness(null));
    }
  }, [detail, selectedIteration, activeTab, annotationStatusFilter, annotationResultFilter, annotationAttributionFilter, annotationPage, annotationPageSize]);

  const saveAnnotationItems = async (items: any[], successText: string, review = false) => {
    if (!items.length) return;
    await runAction(
      () => api.saveOptimizationAnnotations(campaignId, {
        iteration_id: selectedIteration?.id ?? null,
        items,
        review,
      }),
      successText,
    );
  };

  const openAnnotationModal = (row: any) => {
    setAnnotationModalRow(row);
    annotationForm.setFieldsValue({
      expected_answer: row.annotation.expected_answer || '',
      rationale: row.annotation.rationale || '',
      segments: row.annotation.segments || [],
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
      segments: values.segments || [],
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

  const openEditModal = () => {
    setEditModalOpen(true);
    editForm.setFieldsValue({
      name: campaign?.name,
      description: campaign?.description,
      thinker_llm_config_id: campaign?.thinker_llm_config_id ?? undefined,
      thinker_endpoint_id: campaign?.thinker_endpoint_id ?? undefined,
      gate_policy_id: campaign?.gate_policy_id ?? undefined,
      max_iterations: campaign?.max_iterations,
      thinker_token_budget: campaign?.thinker_token_budget,
    });
  };

  const handleEditSave = async () => {
    let values: any;
    try {
      values = await editForm.validateFields();
    } catch {
      return;
    }
    setEditSubmitting(true);
    try {
      await api.updateOptimizationCampaign(campaignId, values);
      message.success('任务配置已更新');
      setEditModalOpen(false);
      await loadDetail();
    } catch (error: any) {
      message.error(error?.response?.data?.detail || '更新任务配置失败');
    } finally {
      setEditSubmitting(false);
    }
  };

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
        run_eval: values.run_eval !== false,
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
            icon={<ThunderboltOutlined />}
            loading={busy}
            disabled={iteration.status !== 'PATCH_READY'}
            onClick={() =>
              runAction(
                () => api.startIterationEvaluation(campaignId, iteration.id),
                '候选评测已启动',
              )
            }
          >
            启动候选评测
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
                  api.saveOptimizationAnnotations(campaignId, {
                    iteration_id: iteration.id,
                    items: (iteration.annotation_candidates_json || [])
                      .filter((item: any) => item.row_id != null)
                      .map((item: any) => ({
                        row_id: item.row_id,
                        expected_answer: item.expected_answer || '',
                        rationale: item.rationale || '',
                        segments: item.segments || [],
                        status: 'candidate',
                        source: 'model',
                        confidence: item.confidence ?? null,
                      })),
                  }),
                '已采纳为候选（待复核），请在标注工作台逐条复核',
              )
            }
          >
            采纳建议为候选（待复核）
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
    const adoptThinker = async () => {
      // F2：模型建议只落候选（待复核），不允许直通确认
      const items = annotationRows
        .filter((row: any) => row.annotation.thinker_expected_answer)
        .map((row: any) => ({
          ...row.annotation,
          expected_answer: row.annotation.thinker_expected_answer,
          rationale: row.annotation.thinker_rationale,
          status: 'candidate',
          source: 'model',
          confidence: row.annotation.confidence ?? 0.8,
        }));
      await saveAnnotationItems(items, `已采纳 ${items.length} 条 Thinker 建议（待复核）`);
    };

    const confirmVisible = async () => {
      // 模型来源的候选必须逐条复核（点行内"复核确认"），不参与批量确认
      const items = annotationRows
        .filter((row: any) => row.annotation.expected_answer && row.annotation.source !== 'model')
        .map((row: any) => ({
          ...row.annotation,
          status: 'confirmed',
          source: 'human',
        }));
      if (!items.length) {
        message.info('本页没有可批量确认的人工标注：模型建议请逐条复核确认');
        return;
      }
      await saveAnnotationItems(items, `已确认 ${items.length} 条标注`);
    };

    const reviewRow = async (row: any) => {
      // 逐条人工复核后显式确认模型建议
      await saveAnnotationItems(
        [{ ...row.annotation, status: 'confirmed', source: 'model' }],
        '已复核确认该条模型建议',
        true,
      );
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
        title: '失败归因',
        key: 'attribution',
        width: 150,
        render: (_: unknown, row: any) => {
          if (!row.error && row.is_pass !== false) return <Tag>无需归因</Tag>;
          const info = row.attribution;
          if (!info) return <Tag color="default">未归因</Tag>;
          const colorMap: Record<string, string> = {
            execution_error: 'red',
            deterministic: 'orange',
            judge: 'purple',
            unknown: 'default',
          };
          const labelMap: Record<string, string> = {
            execution_error: '执行错误',
            deterministic: '确定性失败',
            judge: 'Judge 主观判败',
            unknown: '未归因',
          };
          return (
            <Tooltip title={info.detail}>
              <Tag color={colorMap[info.category] || 'default'}>
                {labelMap[info.category] || info.category}
              </Tag>
            </Tooltip>
          );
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
        render: (_: unknown, row: any) => {
          const segmentCount = (row.annotation.segments || []).length;
          return (
            <Space direction="vertical" size={0}>
              {row.annotation.expected_answer && <Text>答案：{row.annotation.expected_answer}</Text>}
              {!row.annotation.expected_answer && segmentCount > 0 && (
                <Text>整条答案：-（分段校正 {segmentCount} 处）</Text>
              )}
              {row.annotation.expected_answer && segmentCount > 0 && (
                <Text type="secondary">另有分段校正 {segmentCount} 处</Text>
              )}
              <Text type="secondary">依据：{row.annotation.rationale || '-'}</Text>
            </Space>
          );
        },
      },
      {
        title: '状态',
        key: 'status',
        width: 120,
        render: (_: unknown, row: any) => (
          <Space size={2} direction="vertical">
            {row.stale ? (
              <Tooltip title="标注口径（指标配置/响应映射/关注字段）已变更，需重新确认后才进入优化上下文">
                <Tag color="warning">待重新确认</Tag>
              </Tooltip>
            ) : (
              <Tag color={annotationStatusColor[row.annotation.status] || 'default'}>
                {row.annotation.status}
              </Tag>
            )}
            {row.annotation.source === 'model' && row.annotation.status === 'candidate' && !row.stale && (
              <Tag color="orange">待复核</Tag>
            )}
          </Space>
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
                status: 'candidate',
                source: 'model',
              }], '已采纳该条建议（待复核）')}
            >
              采纳建议
            </Button>
            {row.annotation.source === 'model' && row.annotation.status === 'candidate' && !row.stale && (
              <Button
                type="link"
                size="small"
                style={{ color: '#fa8c16' }}
                onClick={() => reviewRow(row)}
              >
                复核确认
              </Button>
            )}
          </Space>
        ),
      },
    ];

    return (
      <Space direction="vertical" size="middle" style={{ width: '100%' }}>
        <Text type="secondary">
          只展示本任务 dev baseline 的明细；holdout 失败明细与答案不会进入这里，也不会进入 Thinker。
        </Text>
        {!selectedIteration && annotationReadiness && (
          annotationReadiness.ready ? (
            <Alert
              type="success"
              showIcon
              message="先行标注模式：baseline 已完成且全部用例有执行结果，可直接标注失败用例"
              description={`失败用例 ${annotationReadiness.failed_rows} 条（共 ${annotationReadiness.dev_row_total} 条）；已提前标注 ${annotationReadiness.pre_annotations?.total ?? 0} 条（确认 ${annotationReadiness.pre_annotations?.confirmed ?? 0} / 候选 ${annotationReadiness.pre_annotations?.candidate ?? 0} / 驳回 ${annotationReadiness.pre_annotations?.rejected ?? 0}）。确认后的标注会自动进入后续 Thinker 分析上下文。失败行已按归因分流：确定性失败可补期望值；Judge 主观判败请按主观口径标注，勿补写唯一正确答案。`}
            />
          ) : (
            <Alert
              type="warning"
              showIcon
              message="标注尚未就绪，暂不能提前介入"
              description={(annotationReadiness.blockers || []).join('；')}
            />
          )
        )}
        {annotationReadiness?.evaluation_focus?.target_fields?.length > 0 && (
          <Alert
            type="info"
            showIcon
            message={`评测关注字段：${annotationReadiness.evaluation_focus.target_fields.join('、')}`}
            description="来自 baseline 评测场景的指标配置。标注与提示词优化只需针对这些字段；其余字段（如 userType、judgmentBasic 等）的输出瑕疵不在评测口径内，可忽略。"
          />
        )}
        {selectedIteration && (
          <Text type="secondary">
            当前为迭代 {selectedIteration.iteration_no} 标注视图：已合并先行标注与 Thinker 建议。
          </Text>
        )}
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
          <Select
            style={{ width: 160 }}
            value={annotationResultFilter}
            onChange={(value) => {
              setAnnotationResultFilter(value);
              setAnnotationPage(1);
            }}
            options={[
              { label: '全部结果', value: 'all' },
              { label: '仅失败用例', value: 'failed' },
              { label: '仅错误用例', value: 'error' },
              { label: '仅通过用例', value: 'passed' },
            ]}
          />
          <Select
            style={{ width: 170 }}
            value={annotationAttributionFilter}
            onChange={(value) => {
              setAnnotationAttributionFilter(value);
              setAnnotationPage(1);
            }}
            options={[
              { label: '全部归因', value: 'all' },
              { label: '执行错误', value: 'execution_error' },
              { label: '确定性失败', value: 'deterministic' },
              { label: 'Judge 主观判败', value: 'judge' },
              { label: '未归因', value: 'none' },
            ]}
          />
          <Button icon={<ThunderboltOutlined />} onClick={adoptThinker} disabled={busy}>
            采纳 Thinker 建议（待复核）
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

  const fmtNum = (value: number | null | undefined): string => {
    if (value === null || value === undefined) return '-';
    return value.toLocaleString('zh-CN');
  };

  const fmtTokens = (value: number | null | undefined): string => {
    if (value === null || value === undefined) return '-';
    if (value >= 10000) return `${(value / 10000).toFixed(1)} 万`;
    return fmtNum(value);
  };

  const renderCostPanel = () => {
    const est = costEstimate;
    if (!est) {
      return (
        <Card size="small" title="预计消耗" loading={costLoading}>
          <Text type="secondary">暂无可用预估数据。</Text>
        </Card>
      );
    }
    const sourceLabel: Record<string, string> = {
      reported_usage: '接口实际 usage',
      estimated_from_chars: '按字符粗估',
      unavailable: '暂无样本',
    };
    return (
      <Card
        size="small"
        title="预计消耗（执行前预估 · 最坏上界）"
        loading={costLoading}
        extra={
          <Space size={4}>
            <Tag color={est.measurement.token_source === 'reported_usage' ? 'success' : 'warning'}>
              {sourceLabel[est.measurement.token_source] || est.measurement.token_source}
            </Tag>
            <Button size="small" type="link" onClick={loadCostEstimate}>刷新</Button>
          </Space>
        }
      >
        <Space direction="vertical" size="small" style={{ width: '100%' }}>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 24 }}>
            <Statistic title="剩余轮次" value={est.limits.iterations_remaining} suffix={`/ ${est.limits.max_iterations}`} />
            <Statistic title="每轮接口调用" value={est.per_iteration.endpoint_calls_nominal} suffix="次" />
            <Statistic title="最坏总调用" value={est.worst_case.endpoint_calls} suffix="次" />
            <Statistic title="最坏总 token" value={fmtTokens(est.worst_case.total_tokens)} />
            <Statistic title="预计耗时" value={est.worst_case.estimated_minutes ?? '-'} suffix="分钟" />
          </div>
          <Divider style={{ margin: '8px 0' }} />
          <Descriptions bordered size="small" column={2}>
            <Descriptions.Item label="dev 样本数">{fmtNum(est.scope.dev_rows)} 条</Descriptions.Item>
            <Descriptions.Item label="validation 样本数">{fmtNum(est.scope.validation_rows)} 条</Descriptions.Item>
            <Descriptions.Item label="holdout 样本数">{fmtNum(est.scope.holdout_rows)} 条</Descriptions.Item>
            <Descriptions.Item label="baseline 失败样本">
              {fmtNum(est.scope.baseline_failed_rows)} 条
              {est.scope.baseline_failed_rows !== null && (
                <Text type="secondary">（Thinker 只读 {est.scope.thinker_rows_actually_read} 条）</Text>
              )}
            </Descriptions.Item>
            <Descriptions.Item label="Judge 调用">
              {est.scope.judge_llm_metrics.length
                ? `${fmtNum(est.worst_case.judge_calls)} 次（${est.scope.judge_llm_metrics.join('、')}）`
                : '0（确定性指标）'}
            </Descriptions.Item>
            <Descriptions.Item label="单次调用均值">
              {est.measurement.avg_latency_ms ? `${fmtNum(est.measurement.avg_latency_ms)} ms · ` : ''}
              {fmtTokens(est.measurement.avg_total_tokens)} token
            </Descriptions.Item>
            <Descriptions.Item label="Thinker 预算">
              {fmtNum(est.limits.thinker_token_used)} / {fmtNum(est.limits.thinker_token_budget)} token
            </Descriptions.Item>
            <Descriptions.Item label="已发生">
              {est.actual.iterations} 轮 · {fmtNum(est.actual.endpoint_calls)} 次调用 · {fmtTokens(est.actual.thinker_tokens)} token
            </Descriptions.Item>
          </Descriptions>
          <Alert
            type="info"
            showIcon
            message="口径说明"
            description={
              <ul style={{ margin: 0, paddingLeft: 18 }}>
                {est.caveats.map((item, index) => <li key={index}>{item}</li>)}
              </ul>
            }
          />
        </Space>
      </Card>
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
          {renderCostPanel()}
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
              loading={busy}
              onClick={() =>
                runAction(
                  () => api.iterateOptimizationCampaign(campaignId, { use_thinker: true, run_eval: false }),
                  '补丁已生成，未启动评测',
                )
              }
              disabled={campaign.status === 'PUBLISHED' || pendingPublish}
            >
              仅生成补丁（不评测）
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
            <Button icon={<EditOutlined />} onClick={openEditModal}>
              编辑任务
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
          <Form.Item name="run_eval" initialValue={true} valuePropName="checked">
            <Checkbox>提交后立即启动候选评测（不勾选则仅登记补丁，确认后再启动评测）</Checkbox>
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
        {annotationModalRow?.attribution?.category === 'judge' && (
          <Alert
            type="warning"
            showIcon
            style={{ marginBottom: 12 }}
            message="Judge 主观判败行"
            description="该行由 Judge 主观判败：请以期望表现说明描述应有的输出（要点/语气/完整度），不要填写唯一正确答案；判断依据必填。"
          />
        )}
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
          <Form.Item
            noStyle
            shouldUpdate={(prev, cur) => (prev.segments || []).length !== (cur.segments || []).length}
          >
            {({ getFieldValue }) => {
              const segmentCount = (getFieldValue('segments') || []).length;
              const isJudge = annotationModalRow?.attribution?.category === 'judge';
              return (
                <Form.Item
                  name="expected_answer"
                  label={isJudge ? '期望表现说明（可选）' : '整条正确答案'}
                  rules={[
                    {
                      validator: (_rule, value) => {
                        if (isJudge) return Promise.resolve();
                        return (value && value.trim()) || segmentCount > 0
                          ? Promise.resolve()
                          : Promise.reject(
                              new Error('请填写整条正确答案，或添加至少一个分段校正点'),
                            );
                      },
                    },
                  ]}
                  extra={
                    isJudge
                      ? '主观判败行：此处填期望表现描述（应包含哪些要点、语气如何），而非唯一正确答案；判断依据必填。'
                      : '输出整体重写时填完整答案；只需校正部分事项时可留空，改用下方分段校正。'
                  }
                >
                  <TextArea
                    rows={4}
                    placeholder={isJudge ? '期望输出应表现成什么样（要点/语气/完整度）' : '这题完整正确答案应该是什么'}
                  />
                </Form.Item>
              );
            }}
          </Form.Item>
          <Form.Item label="分段校正（针对输出中部分事项）" style={{ marginBottom: 0 }}>
            <Form.List name="segments">
              {(fields, { add, remove }) => (
                <div style={{ marginBottom: 8 }}>
                  {fields.map((field) => (
                    <Space
                      key={field.key}
                      direction="vertical"
                      size={4}
                      style={{
                        display: 'flex',
                        background: '#fafafa',
                        padding: 8,
                        borderRadius: 4,
                        marginBottom: 8,
                      }}
                    >
                      <Space.Compact style={{ width: '100%' }}>
                        <Form.Item
                          name={[field.name, 'target']}
                          noStyle
                          rules={[{ required: true, message: '请指明针对输出的哪个部分' }]}
                        >
                          <AutoComplete
                            options={(annotationReadiness?.evaluation_focus?.target_fields || []).map(
                              (name: string) => ({ value: name }),
                            )}
                            placeholder="针对输出的哪个部分，可选评测关注字段"
                            filterOption={(input, option) =>
                              String(option?.value ?? '').toLowerCase().includes(input.toLowerCase())
                            }
                          />
                        </Form.Item>
                        <Button onClick={() => remove(field.name)}>删除</Button>
                      </Space.Compact>
                      <Form.Item
                        name={[field.name, 'expected_answer']}
                        noStyle
                        rules={[{ required: true, message: '请填写该部分的正确答案' }]}
                      >
                        <TextArea rows={2} placeholder="该部分的正确答案" />
                      </Form.Item>
                      <Form.Item name={[field.name, 'rationale']} noStyle>
                        <Input placeholder="校正理由（可选），如：提示词缺少xxx约束" />
                      </Form.Item>
                    </Space>
                  ))}
                  <Button type="dashed" block onClick={() => add({ target: '', expected_answer: '', rationale: '' })}>
                    + 添加校正点
                  </Button>
                </div>
              )}
            </Form.List>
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
      <Modal
        title="编辑优化任务"
        open={editModalOpen}
        onCancel={() => setEditModalOpen(false)}
        onOk={handleEditSave}
        okText="保存"
        cancelText="取消"
        confirmLoading={editSubmitting}
        width={640}
        destroyOnClose
      >
        <Alert
          type="info"
          showIcon
          message="被测接口与 baseline 属于口径冻结项，创建后不可修改，保证候选评测与 baseline 同口径。"
          style={{ marginBottom: 16 }}
        />
        <Form form={editForm} layout="vertical" preserve={false}>
          <Form.Item
            name="name"
            label="任务名称"
            rules={[{ required: true, message: '请输入任务名称' }]}
          >
            <Input />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input.TextArea rows={2} />
          </Form.Item>
          <Form.Item name="thinker_llm_config_id" label="Thinker LLM 配置">
            <Select allowClear placeholder="选择外部 OpenAI 兼容模型">
              {llmConfigs.map((item) => (
                <Option key={item.id} value={item.id}>
                  {item.name} · {item.model_name}
                </Option>
              ))}
            </Select>
          </Form.Item>
          <Form.Item name="thinker_endpoint_id" label="Thinker Endpoint（覆盖 LLM 配置）">
            <Select allowClear placeholder="非 OpenAI 协议的外部 Agent 服务">
              {endpoints.map((item) => (
                <Option key={item.id} value={item.id}>
                  {item.name}
                </Option>
              ))}
            </Select>
          </Form.Item>
          <Form.Item name="gate_policy_id" label="门禁策略">
            <Select allowClear placeholder="留空使用默认策略">
              {policies.map((item) => (
                <Option key={item.id} value={item.id}>
                  {item.name}
                </Option>
              ))}
            </Select>
          </Form.Item>
          <Form.Item
            name="max_iterations"
            label="最大迭代次数"
            rules={[
              {
                validator: (_rule, value) =>
                  value === undefined || value === null || value >= campaign.current_iteration
                    ? Promise.resolve()
                    : Promise.reject(new Error(`不能小于已完成轮次 ${campaign.current_iteration}`)),
              },
            ]}
          >
            <InputNumber min={1} max={20} style={{ width: '100%' }} />
          </Form.Item>
          <Form.Item
            name="thinker_token_budget"
            label="Thinker token 预算"
            extra="预算耗尽会自动停机。"
          >
            <InputNumber min={1000} max={5000000} step={10000} style={{ width: '100%' }} />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
};

export default OptimizationDetailPage;
