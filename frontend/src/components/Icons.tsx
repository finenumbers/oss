import React from 'react';

interface IconProps {
  size?: number;
  className?: string;
}

export const TableIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <rect x="1.5" y="2.5" width="13" height="11" rx="1.2" stroke="currentColor" strokeWidth="1.3" />
    <path d="M1.5 6h13M6 6v7.5M10.5 6v7.5" stroke="currentColor" strokeWidth="1.2" />
  </svg>
);

export const PhoneIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M4.2 2.2h2.3l1 2.7-1.4 1.1a8.2 8.2 0 0 0 3.9 3.9l1.1-1.4 2.7 1v2.3c0 .6-.5 1.1-1.1 1.1A10.7 10.7 0 0 1 3.1 3.3c0-.6.5-1.1 1.1-1.1Z"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinejoin="round"
    />
  </svg>
);

export const NetworkIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <circle cx="8" cy="3" r="1.8" stroke="currentColor" strokeWidth="1.3" />
    <circle cx="3.2" cy="12.5" r="1.8" stroke="currentColor" strokeWidth="1.3" />
    <circle cx="12.8" cy="12.5" r="1.8" stroke="currentColor" strokeWidth="1.3" />
    <path d="M8 4.8V8m0 0L4.3 11M8 8l3.7 3" stroke="currentColor" strokeWidth="1.3" />
  </svg>
);

export const FilterIcon: React.FC<IconProps> = ({ size = 11, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M2 3h12l-4.6 5.3v4.4l-2.8 1.3V8.3L2 3Z"
      stroke="currentColor"
      strokeWidth="1.4"
      strokeLinejoin="round"
    />
  </svg>
);

export const SearchIcon: React.FC<IconProps> = ({ size = 13, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <circle cx="7" cy="7" r="4.8" stroke="currentColor" strokeWidth="1.4" />
    <path d="M10.7 10.7L14 14" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
  </svg>
);

export const RefreshIcon: React.FC<IconProps> = ({ size = 13, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M13.5 8a5.5 5.5 0 1 1-1.4-3.7M13.5 2.5v2.8h-2.8"
      stroke="currentColor"
      strokeWidth="1.4"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);

export const CollapseIcon: React.FC<IconProps & { collapsed: boolean }> = ({
  size = 14,
  collapsed,
  className,
}) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d={collapsed ? 'M6 3.5L10.5 8 6 12.5' : 'M10 3.5L5.5 8 10 12.5'}
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);

export const ChevronDownIcon: React.FC<IconProps> = ({ size = 11, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M4 6l4 4 4-4"
      stroke="currentColor"
      strokeWidth="1.6"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);

export const GearIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" className={className} aria-hidden="true">
    <path
      d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08a2 2 0 0 0 2.73-.73l.22-.39a2 2 0 0 0-.73-2.73l-.15-.08a2 2 0 0 1-1-1.74v-.5a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"
      stroke="currentColor"
      strokeWidth="1.9"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
    <circle cx="12" cy="12" r="3" stroke="currentColor" strokeWidth="1.9" />
  </svg>
);

export const EyeIcon: React.FC<IconProps & { off?: boolean }> = ({ size = 13, off = false, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M1.8 8s2.3-4 6.2-4 6.2 4 6.2 4-2.3 4-6.2 4-6.2-4-6.2-4Z"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinejoin="round"
    />
    <circle cx="8" cy="8" r="1.8" stroke="currentColor" strokeWidth="1.3" />
    {off && <path d="M2.5 13.5L13.5 2.5" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" />}
  </svg>
);

export const DownloadIcon: React.FC<IconProps> = ({ size = 12, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M8 2.2v7.8m0 0-3-3m3 3 3-3M2.5 12.8h11"
      stroke="currentColor"
      strokeWidth="1.4"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);

export const UploadIcon: React.FC<IconProps> = ({ size = 12, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M8 10V2.2m0 0-3 3m3-3 3 3M2.5 12.8h11"
      stroke="currentColor"
      strokeWidth="1.4"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);

export const TagIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M2.4 2.4h4.8l6.2 6.2a1 1 0 0 1 0 1.4l-3.4 3.4a1 1 0 0 1-1.4 0L2.4 7.2V2.4Z"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinejoin="round"
    />
    <circle cx="5.4" cy="5.4" r="0.9" fill="currentColor" />
  </svg>
);

export const HashIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M3 6h10M2.5 10h10M6.2 2.5 4.8 13.5M11.2 2.5 9.8 13.5"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinecap="round"
    />
  </svg>
);

export const CoinsIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <ellipse cx="6.8" cy="5" rx="4.2" ry="2" stroke="currentColor" strokeWidth="1.3" />
    <path
      d="M2.6 5v6c0 1.1 1.9 2 4.2 2s4.2-.9 4.2-2V5M2.6 8c0 1.1 1.9 2 4.2 2s4.2-.9 4.2-2"
      stroke="currentColor"
      strokeWidth="1.3"
    />
    <path
      d="M11 6.8c1.4.3 2.4 1 2.4 1.8v3.2c0 .8-1 1.5-2.4 1.8"
      stroke="currentColor"
      strokeWidth="1.2"
      strokeLinecap="round"
    />
  </svg>
);

export const SlidersIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M2.5 4h11M2.5 8h11M2.5 12h11"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinecap="round"
    />
    <circle cx="5.5" cy="4" r="1.5" fill="var(--bg-sidebar, #fff)" stroke="currentColor" strokeWidth="1.3" />
    <circle cx="10.5" cy="8" r="1.5" fill="var(--bg-sidebar, #fff)" stroke="currentColor" strokeWidth="1.3" />
    <circle cx="6.5" cy="12" r="1.5" fill="var(--bg-sidebar, #fff)" stroke="currentColor" strokeWidth="1.3" />
  </svg>
);

export const ServerIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <rect x="2" y="2.2" width="12" height="4.8" rx="1" stroke="currentColor" strokeWidth="1.3" />
    <rect x="2" y="9" width="12" height="4.8" rx="1" stroke="currentColor" strokeWidth="1.3" />
    <circle cx="4.5" cy="4.6" r="0.8" fill="currentColor" />
    <circle cx="4.5" cy="11.4" r="0.8" fill="currentColor" />
    <path d="M7.5 4.6h4M7.5 11.4h4" stroke="currentColor" strokeWidth="1.2" strokeLinecap="round" />
  </svg>
);

export const SignalIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <circle cx="8" cy="8.5" r="1.4" fill="currentColor" />
    <path
      d="M5.4 11.1a3.7 3.7 0 0 1 0-5.2M10.6 5.9a3.7 3.7 0 0 1 0 5.2M3.3 13.2a6.6 6.6 0 0 1 0-9.4M12.7 3.8a6.6 6.6 0 0 1 0 9.4"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinecap="round"
    />
  </svg>
);

export const UserIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <circle cx="8" cy="5.2" r="2.6" stroke="currentColor" strokeWidth="1.3" />
    <path
      d="M3 13.4c.7-2.4 2.6-3.6 5-3.6s4.3 1.2 5 3.6"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinecap="round"
    />
  </svg>
);

export const KeyIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <circle cx="5.4" cy="8" r="2.7" stroke="currentColor" strokeWidth="1.3" />
    <path
      d="M8.1 8h5.7M11.6 8v2.1M13.6 8v1.6"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinecap="round"
    />
  </svg>
);

export const LogoutIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M6.2 2.5H3.5a1 1 0 0 0-1 1v9a1 1 0 0 0 1 1h2.7M10.5 5.2 13.5 8l-3 2.8M13.5 8H6"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);

export const GlobeIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <circle cx="8" cy="8" r="5.8" stroke="currentColor" strokeWidth="1.3" />
    <ellipse cx="8" cy="8" rx="2.7" ry="5.8" stroke="currentColor" strokeWidth="1.2" />
    <path d="M2.4 6.2h11.2M2.4 9.8h11.2" stroke="currentColor" strokeWidth="1.2" />
  </svg>
);

export const DatabaseIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <ellipse cx="8" cy="3.8" rx="5.2" ry="1.8" stroke="currentColor" strokeWidth="1.3" />
    <path
      d="M2.8 3.8v8.4c0 1 2.3 1.8 5.2 1.8s5.2-.8 5.2-1.8V3.8M2.8 8c0 1 2.3 1.8 5.2 1.8s5.2-.8 5.2-1.8"
      stroke="currentColor"
      strokeWidth="1.3"
    />
  </svg>
);

export const HistoryIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M2.5 8a5.5 5.5 0 1 0 1.3-3.6M2.5 2.6v2.7h2.7"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
    <path
      d="M8 5v3.2l2.2 1.4"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);

export const PowerIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M8 2.2v5.2M5.2 4.1a5 5 0 1 0 5.6 0"
      stroke="currentColor"
      strokeWidth="1.4"
      strokeLinecap="round"
    />
  </svg>
);

export const FileTextIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <path
      d="M3.5 2.2h6.2l2.8 2.8v8.8H3.5V2.2Z"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinejoin="round"
    />
    <path
      d="M9.5 2.2V5h3M5.5 8h5M5.5 10.6h3.8"
      stroke="currentColor"
      strokeWidth="1.2"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);

export const TerminalIcon: React.FC<IconProps> = ({ size = 14, className }) => (
  <svg width={size} height={size} viewBox="0 0 16 16" fill="none" className={className} aria-hidden="true">
    <rect x="2" y="2.6" width="12" height="10.8" rx="1.6" stroke="currentColor" strokeWidth="1.3" />
    <path
      d="M4.8 6.2 7.2 8l-2.4 1.8M8.3 9.8h2.9"
      stroke="currentColor"
      strokeWidth="1.3"
      strokeLinecap="round"
      strokeLinejoin="round"
    />
  </svg>
);

export function renderBlockIcon(name: string): React.ReactNode {
  switch (name) {
    case 'phone':
      return <PhoneIcon />;
    case 'globe':
      return <GlobeIcon />;
    case 'database':
      return <DatabaseIcon />;
    case 'network':
      return <NetworkIcon />;
    case 'server':
      return <ServerIcon />;
    case 'signal':
      return <SignalIcon />;
    case 'tag':
      return <TagIcon />;
    case 'hash':
      return <HashIcon />;
    case 'coins':
      return <CoinsIcon />;
    case 'sliders':
      return <SlidersIcon />;
    case 'history':
      return <HistoryIcon />;
    case 'file-text':
      return <FileTextIcon />;
    case 'terminal':
      return <TerminalIcon />;
    default:
      return <TableIcon />;
  }
}
