import { describe, expect, it } from 'vitest';
import { isValidIpv4, isValidIpv6, normalizeIpOrCidr } from '../components/IpLookupInput';

describe('IpLookupInput validation & normalization', () => {
  it('validates IPv4 addresses strictly without leading zeros or overflow', () => {
    expect(isValidIpv4('0.0.0.0')).toBe(true);
    expect(isValidIpv4('192.0.2.8')).toBe(true);
    expect(isValidIpv4('255.255.255.255')).toBe(true);

    expect(isValidIpv4('256.1.1.1')).toBe(false);
    expect(isValidIpv4('01.2.3.4')).toBe(false);
    expect(isValidIpv4('192.0.2')).toBe(false);
    expect(isValidIpv4('192.0.2.1.5')).toBe(false);
    expect(isValidIpv4('abc.def.ghi.jkl')).toBe(false);
  });

  it('validates IPv6 addresses and rejects malformed colons such as ":::"', () => {
    expect(isValidIpv6('::')).toBe(true);
    expect(isValidIpv6('::1')).toBe(true);
    expect(isValidIpv6('2001:db8::')).toBe(true);
    expect(isValidIpv6('2001:db8::1')).toBe(true);
    expect(isValidIpv6('2001:0db8:85a3:0000:0000:8a2e:0370:7334')).toBe(true);
    expect(isValidIpv6('::ffff:192.0.2.128')).toBe(true);
    expect(isValidIpv6('2001:db8:0:0:0:ffff:192.0.2.128')).toBe(true);

    expect(isValidIpv6(':::')).toBe(false);
    expect(isValidIpv6(':::1')).toBe(false);
    expect(isValidIpv6('1:::')).toBe(false);
    expect(isValidIpv6(':1::2')).toBe(false);
    expect(isValidIpv6('1::2:')).toBe(false);
    expect(isValidIpv6(':1:2:3:4:5:6:7:8')).toBe(false);
    expect(isValidIpv6('1:2:3:4:5:6:7:8:')).toBe(false);
    expect(isValidIpv6('1::2::3')).toBe(false);
    expect(isValidIpv6('1:2:3:4::5:6:7:8')).toBe(false);
    expect(isValidIpv6('gggg::1')).toBe(false);
    expect(isValidIpv6('12345::1')).toBe(false);
    expect(isValidIpv6('')).toBe(false);
  });

  it('normalizes IP, IP:port, and CIDR prefixes and rejects invalid inputs', () => {
    expect(normalizeIpOrCidr('')).toBe('');
    expect(normalizeIpOrCidr('   ')).toBe('');
    expect(normalizeIpOrCidr(' 192.0.2.8 ')).toBe('192.0.2.8');
    expect(normalizeIpOrCidr('192.0.2.8:5060')).toBe('192.0.2.8');
    expect(normalizeIpOrCidr('192.0.2.0/24')).toBe('192.0.2.0/24');
    expect(normalizeIpOrCidr('0.0.0.0/0')).toBe('0.0.0.0/0');
    expect(normalizeIpOrCidr('2001:db8::/32')).toBe('2001:db8::/32');
    expect(normalizeIpOrCidr('::1/128')).toBe('::1/128');

    expect(normalizeIpOrCidr(':::')).toBeNull();
    expect(normalizeIpOrCidr(':::/64')).toBeNull();
    expect(normalizeIpOrCidr('192.0.2.0/33')).toBeNull();
    expect(normalizeIpOrCidr('192.0.2.0/024')).toBeNull();
    expect(normalizeIpOrCidr('::1/129')).toBeNull();
    expect(normalizeIpOrCidr('not-an-ip')).toBeNull();
  });
});
