import React, { useCallback, useEffect, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import {
  Button,
  Descriptions,
  Form,
  Input,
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
  ReloadOutlined,
  RollbackOutlined,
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

const OptimizationDetailPage: React.FC = () => {
  const { id } = useParams<{ id: string }>();
  const campaignId = Number(id);
  const navigate = useNavigate();
  const [form] = Form.useForm();
  const [detail, setDetail] = useState<CampaignDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [selectedIteration, setSelectedIteration] = useState<OptimizationIteration | null>(null);
  const [patchModalOpen, setPatchModalOpen] = useState(false);
  const [rollbackModalOpen, setRollbackModalOpen] = useState(false);
  const [rollbackVersionId, setRollbackVersionId] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);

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
      item.holdout_task_status === 'running' ||
      item.holdout_task_status === 'pending',
  );

  useEffect(() => {
    if (!hasRunning) return;
    const timer = window.setInterval(loadDetail, 2000);
    return () => window.clearInterval(timer);
  }, [hasRunning, loadDetail]);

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
                    annotation_ids: (iteration.annotation_candidates_json || []).map(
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
              disabled={campaign.status === 'PUBLISHED'}
            >
              执行 Thinker 迭代
            </Button>
            <Button onClick={() => setPatchModalOpen(true)} disabled={campaign.status === 'PUBLISHED'}>
              手工提交补丁
            </Button>
            <Button icon={<RollbackOutlined />} onClick={() => setRollbackModalOpen(true)}>
              回滚版本
            </Button>
          </Space>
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
      key: 'diff',
      label: '提示词对比',
      children: (
        <div style={{ display: 'flex', gap: 16 }}>
          <div style={{ flex: 1 }}>
            <Text strong>基线 / 当前提示词</Text>
            <pre style={{ background: '#fafafa', padding: 12, minHeight: 320, overflow: 'auto' }}>
              {currentVersion?.content || ''}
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

        <Tabs items={tabItems} />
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
