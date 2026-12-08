import React, { useEffect, useState, useCallback } from 'react';
import {
  Table,
  Button,
  Modal,
  Form,
  Input,
  InputNumber,
  Space,
  message,
  Popconfirm,
  Tag,
  Typography,
  Spin,
  Descriptions,
  Upload,
  Dropdown,
} from 'antd';
import {
  ArrowLeftOutlined,
  PlusOutlined,
  DeleteOutlined,
  CopyOutlined,
  EditOutlined,
  UploadOutlined,
  DownloadOutlined,
} from '@ant-design/icons';
import { useParams, useNavigate, useSearchParams } from 'react-router-dom';
import type { Dataset, DatasetRow, FieldDefinition, PaginatedResponse } from '../types';
import * as api from '../services/api';
import FieldLabel from '../components/FieldLabel';

const { Title, Text, Paragraph } = Typography;

const JSON_FIELD_TYPES = new Set(['conversation', 'tool_call_list', 'text_list', 'tags', 'json']);

const isJsonValue = (val: any): boolean =>
  val !== null && val !== undefined && typeof val === 'object';

const JsonPreviewModal: React.FC<{
  open: boolean;
  title: string;
  data: any;
  onClose: () => void;
}> = ({ open, title, data, onClose }) => (
  <Modal
    title={<Space><Tag color="blue">JSON</Tag>{title}</Space>}
    open={open}
    onCancel={onClose}
    footer={<Button onClick={onClose}>关闭</Button>}
    width={720}
  >
    <pre
      style={{
        background: '#f5f5f5',
        padding: 16,
        borderRadius: 8,
        maxHeight: 500,
        overflow: 'auto',
        fontSize: 13,
        lineHeight: 1.6,
        whiteSpace: 'pre-wrap',
        wordBreak: 'break-word',
      }}
    >
      {JSON.stringify(data, null, 2)}
    </pre>
  </Modal>
);

const DatasetDetailPage: React.FC = () => {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const datasetId = Number(id);
  const targetRowId = Number(searchParams.get('rowId')) || null;
  const targetRowIndexParam = searchParams.get('rowIndex');
  const targetRowIndex = targetRowIndexParam === null ? null : Number(targetRowIndexParam);
  const hasTargetRowIndex = targetRowIndex !== null && Number.isFinite(targetRowIndex);

  const [dataset, setDataset] = useState<Dataset | null>(null);
  const [rows, setRows] = useState<DatasetRow[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [appliedFilters, setAppliedFilters] = useState<api.DatasetRowFilters>({});
  const [loading, setLoading] = useState(false);
  const [rowsLoading, setRowsLoading] = useState(false);
  const [addRowModalOpen, setAddRowModalOpen] = useState(false);
  const [editingRow, setEditingRow] = useState<DatasetRow | null>(null);
  const [importModalOpen, setImportModalOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [rowForm] = Form.useForm();
  const [searchForm] = Form.useForm();
  const [jsonPreview, setJsonPreview] = useState<{ open: boolean; title: string; data: any }>({
    open: false, title: '', data: null,
  });

  const fetchDataset = useCallback(async () => {
    setLoading(true);
    try {
      const data = await api.getDataset(datasetId);
      setDataset(data);
    } catch {
      message.error('加载数据集信息失败');
    } finally {
      setLoading(false);
    }
  }, [datasetId]);

  const fetchRows = useCallback(async () => {
    setRowsLoading(true);
    try {
      const res: PaginatedResponse<DatasetRow> = await api.listDatasetRows(
        datasetId,
        page,
        pageSize,
        appliedFilters
      );
      setRows(res.items || []);
      setTotal(res.total || 0);
    } catch {
      message.error('加载数据行失败');
    } finally {
      setRowsLoading(false);
    }
  }, [datasetId, page, pageSize, appliedFilters]);

  useEffect(() => {
    fetchDataset();
  }, [fetchDataset]);

  useEffect(() => {
    fetchRows();
  }, [fetchRows]);

  useEffect(() => {
    if (!hasTargetRowIndex) return;
    if (targetRowIndex === null) return;
    const nextPage = Math.floor(targetRowIndex / pageSize) + 1;
    if (nextPage > 0 && nextPage !== page) {
      setPage(nextPage);
    }
  }, [hasTargetRowIndex, page, pageSize, targetRowIndex]);

  const toFormValues = (row: DatasetRow) => {
    const values: Record<string, any> = {};
    fieldSchema.forEach((field) => {
      const value = row.data?.[field.name];
      if (value === null || value === undefined) return;
      values[field.name] =
        JSON_FIELD_TYPES.has(field.type) || typeof value === 'object'
          ? JSON.stringify(value, null, 2)
          : value;
    });
    return values;
  };

  const openAddRow = () => {
    setEditingRow(null);
    rowForm.resetFields();
    setAddRowModalOpen(true);
  };

  const openEditRow = (row: DatasetRow) => {
    setEditingRow(row);
    rowForm.resetFields();
    rowForm.setFieldsValue(toFormValues(row));
    setAddRowModalOpen(true);
  };

  const closeRowModal = () => {
    setAddRowModalOpen(false);
    setEditingRow(null);
    rowForm.resetFields();
  };

  const handleSaveRow = async () => {
    try {
      const values = await rowForm.validateFields();
      setSubmitting(true);
      if (editingRow) {
        await api.updateDatasetRow(datasetId, editingRow.id, values);
        message.success('已保存修改');
      } else {
        await api.createDatasetRow(datasetId, { data: values });
        message.success('添加成功');
      }
      closeRowModal();
      fetchRows();
      fetchDataset();
    } catch {
      message.error(editingRow ? '保存失败' : '添加失败');
    } finally {
      setSubmitting(false);
    }
  };

  const handleDeleteRow = async (rowId: number) => {
    try {
      await api.deleteDatasetRow(datasetId, rowId);
      message.success('删除成功');
      fetchRows();
      fetchDataset();
    } catch {
      message.error('删除失败');
    }
  };

  const handleCloneRow = async (rowId: number) => {
    try {
      await api.cloneDatasetRow(datasetId, rowId, 1);
      message.success('已克隆该行');
      fetchRows();
      fetchDataset();
    } catch {
      message.error('克隆失败');
    }
  };

  const handleImportSuccess = () => {
    setImportModalOpen(false);
    fetchRows();
    fetchDataset();
  };

  const handleExport = async (format: 'csv' | 'json') => {
    try {
      const result = await api.exportDataset(datasetId, format);
      const blobUrl = window.URL.createObjectURL(result.blob);
      const link = document.createElement('a');
      const disposition = result.contentDisposition || '';
      const matched = disposition.match(/filename="?([^"]+)"?/);
      link.href = blobUrl;
      link.download = matched?.[1] || `${dataset?.name || `dataset-${datasetId}`}.${format}`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(blobUrl);
      message.success(`已导出 ${format.toUpperCase()} 文件`);
    } catch {
      message.error('导出失败');
    }
  };

  const truncate = (text: any, maxLen = 100): string => {
    if (text === null || text === undefined) return '-';
    const str = typeof text === 'string' ? text : JSON.stringify(text);
    return str.length > maxLen ? str.slice(0, maxLen) + '...' : str;
  };

  const fieldSchema: FieldDefinition[] = dataset?.field_schema || [];

  const handleSearch = () => {
    const values = searchForm.getFieldsValue(true) as Record<string, any>;
    const fieldFilters: Record<string, string> = {};
    fieldSchema.forEach((field) => {
      const value = values[`field_${field.name}`];
      if (typeof value === 'string' && value.trim()) {
        fieldFilters[field.name] = value.trim();
      }
    });
    setAppliedFilters({
      row_id: typeof values.row_id === 'number' ? values.row_id : undefined,
      row_index: typeof values.row_index === 'number' ? values.row_index : undefined,
      search: typeof values.search === 'string' ? values.search.trim() : undefined,
      field_filters: Object.keys(fieldFilters).length ? fieldFilters : undefined,
    });
    setPage(1);
  };

  const handleResetSearch = () => {
    searchForm.resetFields();
    setAppliedFilters({});
    setPage(1);
  };

  const dataColumns = fieldSchema.map((field) => ({
    title: <FieldLabel field={field} showType={false} />,
    dataIndex: ['data', field.name],
    key: field.name,
    ellipsis: true,
    render: (val: any) => {
      if (val === null || val === undefined) return <Text type="secondary">-</Text>;
      if (JSON_FIELD_TYPES.has(field.type) || isJsonValue(val)) {
        const label = Array.isArray(val)
          ? `[${val.length} 项]`
          : typeof val === 'object'
            ? '{...}'
            : truncate(val, 40);
        return (
          <Button
            type="link"
            size="small"
            style={{ padding: 0 }}
            onClick={() => setJsonPreview({ open: true, title: field.name, data: val })}
          >
            📋 {label} 点击查看
          </Button>
        );
      }
      return truncate(val);
    },
  }));

  const columns = [
    {
      title: 'ID',
      dataIndex: 'id',
      key: 'row_id',
      width: 90,
      fixed: 'left' as const,
      render: (value: number) => <Text strong>{value}</Text>,
    },
    {
      title: '操作',
      key: 'actions',
      width: 160,
      fixed: 'left' as const,
      render: (_: unknown, record: DatasetRow) => (
        <Space size={4}>
          <Button
            size="small"
            icon={<EditOutlined />}
            onClick={() => openEditRow(record)}
            title="编辑此行"
          />
          <Button
            size="small"
            icon={<CopyOutlined />}
            onClick={() => handleCloneRow(record.id)}
            title="克隆此行，追加到数据集末尾"
          />
          <Popconfirm title="确认删除此行？" onConfirm={() => handleDeleteRow(record.id)}>
            <Button size="small" danger icon={<DeleteOutlined />} />
          </Popconfirm>
        </Space>
      ),
    },
    ...dataColumns,
  ];

  const renderFieldInput = (field: FieldDefinition) => {
    switch (field.type) {
      case 'number':
        return <InputNumber style={{ width: '100%' }} />;
      case 'text_list':
        return <Input.TextArea rows={3} placeholder="每行一项，或输入 JSON 数组" />;
      case 'conversation':
        return (
          <Input.TextArea
            rows={4}
            placeholder='JSON 格式的对话数组，如 [{"type":"human","content":"hi"}]'
          />
        );
      case 'tool_call_list':
        return <Input.TextArea rows={3} placeholder="JSON 格式的工具调用列表" />;
      default:
        return <Input.TextArea rows={2} />;
    }
  };

  return (
    <Spin spinning={loading}>
      <style>
        {`
          .dataset-row-highlight > td {
            background: #fff7e6 !important;
            box-shadow: inset 3px 0 0 #faad14;
          }
        `}
      </style>
      <Space style={{ marginBottom: 16 }}>
        <Button icon={<ArrowLeftOutlined />} onClick={() => navigate('/datasets')}>
          返回列表
        </Button>
      </Space>

      {dataset && (
        <Descriptions
          title={
            <Space>
              <Title level={4} style={{ margin: 0 }}>
                {dataset.name}
              </Title>
              <Tag color="blue">{dataset.sample_type}</Tag>
            </Space>
          }
          style={{ marginBottom: 24 }}
          column={3}
        >
          <Descriptions.Item label="数据行数">{dataset.row_count}</Descriptions.Item>
          <Descriptions.Item label="创建时间">
            {new Date(dataset.created_at).toLocaleString('zh-CN')}
          </Descriptions.Item>
          <Descriptions.Item label="描述">{dataset.description || '-'}</Descriptions.Item>
        </Descriptions>
      )}

      <div style={{ background: '#fafafa', padding: 12, borderRadius: 8, marginBottom: 16 }}>
        <Form
          form={searchForm}
          layout="inline"
          style={{ flexWrap: 'wrap', rowGap: 8 }}
        >
          <Form.Item name="row_id" label="行 ID">
            <InputNumber min={1} precision={0} placeholder="精确匹配" style={{ width: 120 }} />
          </Form.Item>
          <Form.Item name="row_index" label="行序号">
            <InputNumber min={0} precision={0} placeholder="精确匹配" style={{ width: 120 }} />
          </Form.Item>
          <Form.Item name="search" label="JSON 模糊">
            <Input allowClear placeholder="在整个 data 中搜索" style={{ width: 200 }} />
          </Form.Item>
          {fieldSchema.map((field) => (
            <Form.Item
              key={field.name}
              name={`field_${field.name}`}
              label={<FieldLabel field={field} showType={false} />}
            >
              <Input allowClear placeholder="按字段值模糊搜索" style={{ width: 180 }} />
            </Form.Item>
          ))}
          <Form.Item>
            <Space>
              <Button type="primary" onClick={handleSearch}>搜索</Button>
              <Button onClick={handleResetSearch}>重置</Button>
            </Space>
          </Form.Item>
        </Form>
        <div style={{ marginTop: 4 }}>
          <Text type="secondary">
            行 ID / 行序号为精确匹配；字段输入按字段值模糊匹配；JSON 模糊会在整个 data 中搜索。
          </Text>
        </div>
      </div>

      <div style={{ display: 'flex', justifyContent: 'flex-end', marginBottom: 16, gap: 8 }}>
        <Dropdown
          menu={{
            items: [
              { key: 'csv', label: '导出 CSV' },
              { key: 'json', label: '导出 JSON' },
            ],
            onClick: ({ key }) => handleExport(key as 'csv' | 'json'),
          }}
        >
          <Button icon={<DownloadOutlined />}>
            导出数据
          </Button>
        </Dropdown>
        <Button icon={<UploadOutlined />} onClick={() => setImportModalOpen(true)}>
          导入数据
        </Button>
        <Button type="primary" icon={<PlusOutlined />} onClick={openAddRow}>
          添加一行
        </Button>
      </div>

      <Table
        rowKey="id"
        loading={rowsLoading}
        columns={columns}
        dataSource={rows}
        rowClassName={(record) => (
          (targetRowId && record.id === targetRowId) ||
          (!targetRowId && hasTargetRowIndex && record.row_index === targetRowIndex)
            ? 'dataset-row-highlight'
            : ''
        )}
        scroll={{ x: 'max-content' }}
        pagination={{
          current: page,
          pageSize: pageSize,
          total: total,
          showSizeChanger: true,
          showTotal: (t) => `共 ${t} 条`,
          onChange: (p, ps) => {
            setPage(p);
            setPageSize(ps);
          },
        }}
      />

      <Modal
        title={editingRow ? `编辑第 ${editingRow.row_index + 1} 行数据` : '添加一行数据'}
        open={addRowModalOpen}
        onOk={handleSaveRow}
        confirmLoading={submitting}
        onCancel={closeRowModal}
        okText={editingRow ? '保存' : '添加'}
        cancelText="取消"
        width={600}
      >
        <Form form={rowForm} layout="vertical" style={{ marginTop: 16 }}>
          {fieldSchema.map((field) => (
            <Form.Item
              key={field.name}
              name={field.name}
              label={<FieldLabel field={field} />}
              rules={
                field.required ? [{ required: true, message: `请输入 ${field.name}` }] : []
              }
            >
              {renderFieldInput(field)}
            </Form.Item>
          ))}
        </Form>
      </Modal>

      <JsonPreviewModal
        open={jsonPreview.open}
        title={jsonPreview.title}
        data={jsonPreview.data}
        onClose={() => setJsonPreview({ open: false, title: '', data: null })}
      />

      <Modal
        title="导入数据"
        open={importModalOpen}
        footer={null}
        onCancel={() => setImportModalOpen(false)}
      >
        <Upload.Dragger
          accept=".csv,.json"
          showUploadList={false}
          beforeUpload={(file) => {
            (async () => {
              try {
                const result = await api.importDataset(datasetId, file as File);
                const importedCount = result.imported_count ?? 0;
                const updatedCount = result.updated_count ?? 0;
                const skippedDuplicates = result.skipped_duplicates ?? 0;
                message.success(
                  `新增 ${importedCount} 条${updatedCount ? `，按 id 更新 ${updatedCount} 条` : ''}${skippedDuplicates ? `，去重跳过 ${skippedDuplicates} 条` : ''}`
                );
                handleImportSuccess();
              } catch {
                message.error('导入失败');
              }
            })();
            return false;
          }}
        >
          <p className="ant-upload-drag-icon">
            <UploadOutlined style={{ fontSize: 32, color: '#1677ff' }} />
          </p>
          <p className="ant-upload-text">点击或拖拽文件上传</p>
          <p className="ant-upload-hint">支持 .csv 和 .json 文件，导入时会自动去重</p>
        </Upload.Dragger>
      </Modal>
    </Spin>
  );
};

export default DatasetDetailPage;
