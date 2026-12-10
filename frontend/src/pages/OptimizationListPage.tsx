import React, { useCallback, useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import {
  Alert,
  Button,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from 'antd';
import { LoadingOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons';

import * as api from '../services/api';
import type { OptimizationCampaign } from '../types';

const { Title, Paragraph } = Typography;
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

const OptimizationListPage: React.FC = () => {
  const navigate = useNavigate();
  const [form] = Form.useForm();
  const creationMode = Form.useWatch('creation_mode', form) || 'manual';
  const watchedEndpointId = Form.useWatch('subject_endpoint_id', form);
  const watchedBaselineId = Form.useWatch('dev_baseline_eval_id', form);
  const watchedFieldPath = Form.useWatch('prompt_field_path', form);
  const [campaigns, setCampaigns] = useState<OptimizationCampaign[]>([]);
  const [reports, setReports] = useState<any[]>([]);
  const [endpoints, setEndpoints] = useState<any[]>([]);
  const [llmConfigs, setLlmConfigs] = useState<any[]>([]);
  const [policies, setPolicies] = useState<any[]>([]);
  const [datasets, setDatasets] = useState<any[]>([]);
  const [scenarios, setScenarios] = useState<any[]>([]);
  const [loading, setLoading] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [promptPreview, setPromptPreview] = useState<any | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);

  const loadResources = useCallback(async () => {
    const [reportData, endpointData, llmData, policyData, datasetData, scenarioData] = await Promise.all([
      api.listReports({ page: 1, page_size: 100 }),
      api.listEndpointTargets(),
      api.listLLMConfigs(),
      api.listGatePolicies(),
      api.listDatasets(),
      api.listScenarios(),
    ]);
    setReports(Array.isArray(reportData) ? reportData : reportData.items || []);
    setEndpoints(Array.isArray(endpointData) ? endpointData : []);
    setLlmConfigs(Array.isArray(llmData) ? llmData : []);
    setPolicies(Array.isArray(policyData) ? policyData : []);
    setDatasets(Array.isArray(datasetData) ? datasetData : datasetData.items || []);
    setScenarios(Array.isArray(scenarioData) ? scenarioData : scenarioData.items || []);
  }, []);

  const loadCampaigns = useCallback(async () => {
    setLoading(true);
    try {
      const data = await api.listOptimizationCampaigns();
      setCampaigns(Array.isArray(data) ? data : []);
    } catch (error: any) {
      message.error(error?.response?.data?.detail || '加载优化任务失败');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadCampaigns();
    loadResources();
  }, [loadCampaigns, loadResources]);

  useEffect(() => {
    if (!watchedEndpointId) {
      setPromptPreview(null);
      setPreviewError(null);
      return;
    }
    let cancelled = false;
    setPreviewLoading(true);
    setPreviewError(null);
    api
      .previewOptimizationPrompt({
        subject_endpoint_id: watchedEndpointId,
        dev_baseline_eval_id: creationMode === 'manual' ? watchedBaselineId || null : null,
        prompt_field_path: watchedFieldPath || null,
      })
      .then((data) => {
        if (cancelled) return;
        setPromptPreview(data);
        if (data?.prompt_text && !form.getFieldValue('initial_prompt_content')) {
          form.setFieldsValue({ initial_prompt_content: data.prompt_text });
        }
      })
      .catch((error: any) => {
        if (cancelled) return;
        setPromptPreview(null);
        setPreviewError(error?.response?.data?.detail || '无法自动识别提示词');
      })
      .finally(() => {
        if (!cancelled) setPreviewLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [watchedEndpointId, watchedBaselineId, watchedFieldPath, creationMode, form]);

  const handleCreate = async () => {
    let values: any;
    try {
      values = await form.validateFields();
    } catch {
      return;
    }
    if (creationMode === 'manual' && !values.dev_baseline_eval_id) {
      message.error('请选择 dev baseline 报告');
      return;
    }
    if (creationMode === 'auto') {
      const missing = ['dataset_id', 'scenario_id', 'baseline_llm_config_id'].filter(
        (key) => !values[key],
      );
      if (missing.length) {
        message.error(`自动切分模式缺少字段: ${missing.join(', ')}`);
        return;
      }
    }
    setSubmitting(true);
    try {
      const payload: any = {
        name: values.name,
        description: values.description,
        subject_endpoint_id: values.subject_endpoint_id,
        thinker_llm_config_id: values.thinker_llm_config_id || null,
        thinker_endpoint_id: values.thinker_endpoint_id || null,
        gate_policy_id: values.gate_policy_id || null,
        initial_prompt_name: values.initial_prompt_name,
        initial_prompt_content: values.initial_prompt_content || null,
        prompt_field_path: values.prompt_field_path || null,
        max_iterations: values.max_iterations || null,
        thinker_token_budget: values.thinker_token_budget ?? 200000,
      };
      if (creationMode === 'auto') {
        Object.assign(payload, {
          dataset_id: values.dataset_id,
          scenario_id: values.scenario_id,
          baseline_llm_config_id: values.baseline_llm_config_id,
          split_field: values.split_field || null,
          split_seed: values.split_seed || null,
          auto_run_baselines: values.auto_run_baselines !== false,
        });
      } else {
        Object.assign(payload, {
          dev_baseline_eval_id: values.dev_baseline_eval_id,
          holdout_baseline_eval_id: values.holdout_baseline_eval_id || null,
        });
      }
      const created = await api.createOptimizationCampaign(payload);
      message.success('优化任务已创建');
      setModalOpen(false);
      form.resetFields();
      setPromptPreview(null);
      setPreviewError(null);
      await loadCampaigns();
      navigate(`/optimizations/${created.id}`);
    } catch (error: any) {
      message.error(error?.response?.data?.detail || '创建优化任务失败');
    } finally {
      setSubmitting(false);
    }
  };

  const reportLabel = (item: any) =>
    `#${item.eval_id} ${item.task_name}${item.dataset_name ? ` · ${item.dataset_name}` : ''}`;

  const columns = [
    {
      title: '任务',
      dataIndex: 'name',
      key: 'name',
      render: (_: string, record: OptimizationCampaign) => (
        <Button type="link" style={{ padding: 0 }} onClick={() => navigate(`/optimizations/${record.id}`)}>
          {record.name}
        </Button>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      render: (value: string) => <Tag color={statusColor[value] || 'default'}>{value}</Tag>,
    },
    {
      title: 'Dev baseline',
      dataIndex: 'dev_baseline_eval_id',
      key: 'dev_baseline_eval_id',
      render: (value: number) => {
        const report = reports.find((item) => item.eval_id === value);
        return report ? reportLabel(report) : `#${value}`;
      },
    },
    {
      title: '当前轮次',
      key: 'current_iteration',
      render: (_: unknown, record: OptimizationCampaign) =>
        `${record.current_iteration} / ${record.max_iterations}`,
    },
    {
      title: '最佳提示词',
      dataIndex: 'best_prompt_version_id',
      key: 'best_prompt_version_id',
      render: (value: number | null) => (value ? `PromptVersion #${value}` : '-'),
    },
    {
      title: '最近门禁',
      key: 'gate',
      render: (_: unknown, record: OptimizationCampaign) => {
        const gate = record.last_gate_result;
        if (!gate) return '-';
        return (
          <Tag color={gate.passed ? 'success' : 'error'}>
            {gate.passed ? '通过' : '未通过'}
          </Tag>
        );
      },
    },
    {
      title: '创建时间',
      dataIndex: 'created_at',
      key: 'created_at',
      render: (value: string) => (value ? new Date(value).toLocaleString() : '-'),
    },
  ];

  return (
    <div className="page-container">
      <Space direction="vertical" size="large" style={{ width: '100%' }}>
        <div>
          <Title level={3}>提示词自优化闭环</Title>
          <Paragraph type="secondary">
            基于 baseline 评测自动分析失败样本、生成提示词候选、同口径复测并通过门禁后发布。
          </Paragraph>
        </div>

        <Space>
          <Button type="primary" icon={<PlusOutlined />} onClick={() => setModalOpen(true)}>
            创建优化任务
          </Button>
          <Button icon={<ReloadOutlined />} onClick={loadCampaigns} loading={loading}>
            刷新
          </Button>
        </Space>

        <Table
          rowKey="id"
          columns={columns}
          dataSource={campaigns}
          loading={loading}
          pagination={{ pageSize: 20, showSizeChanger: true }}
        />
      </Space>

      <Modal
        title="创建优化任务"
        open={modalOpen}
        onCancel={() => setModalOpen(false)}
        onOk={handleCreate}
        okText="创建"
        cancelText="取消"
        confirmLoading={submitting}
        width={720}
        destroyOnClose
      >
        <Form form={form} layout="vertical" preserve={false}>
          <Form.Item name="name" label="任务名称" rules={[{ required: true, message: '请输入任务名称' }]}>
            <Input placeholder="例如：客服回答提示词优化" />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input.TextArea rows={2} />
          </Form.Item>
          <Form.Item
            name="subject_endpoint_id"
            label="被测接口（模板需包含 {{__prompt__}}）"
            rules={[{ required: true, message: '请选择被测接口' }]}
          >
            <Select placeholder="选择被测接口">
              {endpoints.map((item) => (
                <Option key={item.id} value={item.id}>
                  {item.name}
                </Option>
              ))}
            </Select>
          </Form.Item>
          <Form.Item name="creation_mode" label="Baseline 来源" initialValue="manual">
            <Select>
              <Option value="manual">手动选择已有 baseline 报告</Option>
              <Option value="auto">自动切分数据集并创建 baseline</Option>
            </Select>
          </Form.Item>

          {creationMode === 'manual' && (
            <>
              <Form.Item name="dev_baseline_eval_id" label="Dev baseline 报告（用于失败分析）">
                <Select placeholder="选择已完成的 dev 评测报告" showSearch optionFilterProp="children">
                  {reports
                    .filter((item) => item.status === 'completed' && item.evaluation_mode === 'endpoint')
                    .map((item) => (
                      <Option key={item.eval_id} value={item.eval_id}>
                        {reportLabel(item)}
                      </Option>
                    ))}
                </Select>
              </Form.Item>
              <Form.Item name="holdout_baseline_eval_id" label="Holdout baseline 报告（最终验收，可选）">
                <Select allowClear placeholder="选择 holdout 评测报告" showSearch optionFilterProp="children">
                  {reports
                    .filter((item) => item.status === 'completed' && item.evaluation_mode === 'endpoint')
                    .map((item) => (
                      <Option key={item.eval_id} value={item.eval_id}>
                        {reportLabel(item)}
                      </Option>
                    ))}
                </Select>
              </Form.Item>
            </>
          )}

          {creationMode === 'auto' && (
            <>
              <Form.Item name="dataset_id" label="数据集">
                <Select placeholder="选择要自动切分的数据集">
                  {datasets.map((item) => (
                    <Option key={item.id} value={item.id}>
                      {item.name}
                    </Option>
                  ))}
                </Select>
              </Form.Item>
              <Form.Item name="scenario_id" label="评测场景">
                <Select placeholder="选择 baseline 使用的场景">
                  {scenarios.map((item) => (
                    <Option key={item.id} value={item.id}>
                      {item.name}
                    </Option>
                  ))}
                </Select>
              </Form.Item>
              <Form.Item name="baseline_llm_config_id" label="Baseline Judge LLM">
                <Select placeholder="选择 baseline 评测使用的 Judge 模型">
                  {llmConfigs.map((item) => (
                    <Option key={item.id} value={item.id}>
                      {item.name} · {item.model_name}
                    </Option>
                  ))}
                </Select>
              </Form.Item>
              <Form.Item
                name="split_field"
                label="分层字段（可选）"
                extra="例如 demandType；平台会按该字段分层后再按 hash 切分。"
              >
                <Input placeholder="demandType" />
              </Form.Item>
              <Form.Item name="split_seed" label="切分种子（可选）">
                <Input placeholder="留空则自动生成并冻结" />
              </Form.Item>
              <Form.Item name="auto_run_baselines" label="自动启动 baseline 评测" initialValue={true}>
                <Select>
                  <Option value={true}>是</Option>
                  <Option value={false}>否</Option>
                </Select>
              </Form.Item>
            </>
          )}
          <Form.Item name="thinker_llm_config_id" label="Thinker LLM 配置（默认）">
            <Select allowClear placeholder="选择外部 OpenAI 兼容模型">
              {llmConfigs.map((item) => (
                <Option key={item.id} value={item.id}>
                  {item.name} · {item.model_name}
                </Option>
              ))}
            </Select>
          </Form.Item>
          <Form.Item name="thinker_endpoint_id" label="Thinker Endpoint（可选，覆盖 LLM 配置）">
            <Select allowClear placeholder="非 OpenAI 协议的外部 Agent 服务">
              {endpoints.map((item) => (
                <Option key={item.id} value={item.id}>
                  {item.name}
                </Option>
              ))}
            </Select>
          </Form.Item>
          <Form.Item name="gate_policy_id" label="门禁策略（留空使用默认策略）">
            <Select allowClear placeholder="选择门禁策略">
              {policies.map((item) => (
                <Option key={item.id} value={item.id}>
                  {item.name}
                </Option>
              ))}
            </Select>
          </Form.Item>
          <Form.Item name="max_iterations" label="最大迭代次数">
            <Input type="number" min={1} max={20} />
          </Form.Item>
          <Form.Item
            name="thinker_token_budget"
            label="Thinker token 预算"
            initialValue={200000}
            extra="预算耗尽会自动停机，不会无限烧 token。默认 200000。"
          >
            <InputNumber min={1000} max={5000000} step={10000} style={{ width: '100%' }} />
          </Form.Item>
          {previewLoading && (
            <Alert type="info" showIcon icon={<LoadingOutlined />} message="正在识别提示词…" style={{ marginBottom: 12 }} />
          )}
          {previewError && (
            <Alert
              type="warning"
              showIcon
              message="未能自动识别提示词"
              description={previewError}
              style={{ marginBottom: 12 }}
            />
          )}
          {promptPreview?.prompt_text && (
            <Alert
              type="success"
              showIcon
              message={`已自动识别提示词（字段 ${promptPreview.field_path || '-'}），可直接修改下方正文`}
              style={{ marginBottom: 12 }}
            />
          )}
          {promptPreview?.already_injected && (
            <Alert
              type="info"
              showIcon
              message="接口模板已包含 {{__prompt__}}，请填写初始提示词正文"
              style={{ marginBottom: 12 }}
            />
          )}
          <Form.Item
            name="prompt_field_path"
            label="提示词字段路径（可选）"
            extra="自动识别失败时填写，例如 messages.0.content 或 system_prompt。"
          >
            <Input placeholder="messages.0.content" />
          </Form.Item>
          <Form.Item name="initial_prompt_name" label="初始提示词名称（可选）">
            <Input placeholder="留空则自动生成" />
          </Form.Item>
          <Form.Item
            name="initial_prompt_content"
            label="初始提示词正文"
            extra="留空则从被测接口/baseline 自动抽取。正文会通过 {{__prompt__}} 注入请求模板，不要写请求 JSON 结构。"
          >
            <TextArea rows={6} placeholder="你是……" />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
};

export default OptimizationListPage;
